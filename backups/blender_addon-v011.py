bl_info = {
    "name": "Local Blender Web Bridge",
    "author": "Jer",
    "version": (1, 4, 0),
    "blender": (3, 6, 0),
    "category": "3D View",
}

import bpy
import ast
import bmesh
import glob
import json
import math
import mathutils
import os
import queue
import random
import re
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from mathutils import geometry as myGeometryTools
from mathutils import kdtree as myKdTreeTools

myBridgeVersion = "v011"

myCommandQueue = queue.Queue(maxsize=50)
myHttpServer = None
myServerThread = None
myPendingRender = None

myMovieFormats = ("FFMPEG", "AVI_JPEG", "AVI_RAW")
myAllowedWhileRendering = ("status", "list_objects", "object_info", "get_mesh_stats", "get_vertices", "list_commands")
myLongActions = ("render", "render_image", "render_movie")


# --------------------------------------------------
# Helpers
# --------------------------------------------------

def myParseVec(myValue, myFieldName, myCounts=(3,)):
    if not isinstance(myValue, list) or len(myValue) not in myCounts:
        raise ValueError(myFieldName + " must be a list of " + " or ".join(str(n) for n in myCounts) + " numbers")
    myParsed = [float(myItem) for myItem in myValue]
    if not all(math.isfinite(myNum) for myNum in myParsed):
        raise ValueError(myFieldName + " values must be finite numbers")
    return myParsed


def myRequireObject(myObjectName):
    myObject = bpy.data.objects.get(myObjectName)
    if myObject is None:
        raise LookupError("Object not found: " + str(myObjectName))
    return myObject


def myObjectState(myObject):
    return {
        "object": myObject.name,
        "type": myObject.type,
        "location": list(myObject.location),
        "rotation": list(myObject.rotation_euler),
        "scale": list(myObject.scale),
    }


def myApplyTransform(myObject, myCommand):
    if myCommand.get("location") is not None:
        myObject.location = myParseVec(myCommand["location"], "location")
    if myCommand.get("rotation") is not None:
        myObject.rotation_euler = myParseVec(myCommand["rotation"], "rotation")
    if myCommand.get("scale") is not None:
        myObject.scale = myParseVec(myCommand["scale"], "scale")


def myBackToObjectMode():
    try:
        if bpy.context.object and bpy.context.object.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
    except Exception:
        pass


def myCreatePrimitiveMesh(myPrimitiveType, myName):
    myMakers = {
        "cube": bpy.ops.mesh.primitive_cube_add,
        "uv_sphere": bpy.ops.mesh.primitive_uv_sphere_add,
        "ico_sphere": bpy.ops.mesh.primitive_ico_sphere_add,
        "cylinder": bpy.ops.mesh.primitive_cylinder_add,
        "cone": bpy.ops.mesh.primitive_cone_add,
        "torus": bpy.ops.mesh.primitive_torus_add,
        "plane": bpy.ops.mesh.primitive_plane_add,
        "monkey": bpy.ops.mesh.primitive_monkey_add,
    }

    if myPrimitiveType not in myMakers:
        raise ValueError("Unsupported primitive: " + str(myPrimitiveType) + ". Use one of: " + ", ".join(myMakers))

    myBackToObjectMode()
    myBefore = set(bpy.data.objects)
    myMakers[myPrimitiveType](location=(0, 0, 0))

    myCreated = [myObj for myObj in bpy.data.objects if myObj not in myBefore]
    myObject = myCreated[-1] if myCreated else bpy.context.active_object

    if myObject is not None and myName:
        myObject.name = myName
        if myObject.data is not None:
            myObject.data.name = myName

    return myObject


def mySelectObject(myObject):
    myBackToObjectMode()
    bpy.ops.object.select_all(action="DESELECT")
    myObject.select_set(True)
    bpy.context.view_layer.objects.active = myObject


# --------------------------------------------------
# Rendering
# --------------------------------------------------

def myMakeRenderBase(myPreset, myIsMovie):
    myScene = bpy.context.scene

    if myPreset == "keep":
        if not myScene.render.filepath:
            raise RuntimeError("Blender render output path is empty; use the temp or project preset")
        return myScene.render.filepath

    if myPreset == "temp":
        myFolder = os.path.join(tempfile.gettempdir(), "blender_web_render")
    elif myPreset == "project":
        if not bpy.data.filepath:
            raise RuntimeError("Project preset needs a saved .blend file; save it once in Blender first")
        myFolder = bpy.path.abspath("//renders")
    else:
        raise ValueError("Unknown preset: " + str(myPreset) + " (use keep, temp or project)")

    os.makedirs(myFolder, exist_ok=True)
    myName = ("movie_" if myIsMovie else "image_") + time.strftime("%Y%m%d_%H%M%S")
    if myIsMovie:
        myName += "_"
    return os.path.join(myFolder, myName)


def myFindRenderFiles(myBase, myStartTime):
    myPattern = glob.escape(bpy.path.abspath(myBase)) + "*"
    myFiles = [
        myPath for myPath in glob.glob(myPattern)
        if os.path.isfile(myPath) and os.path.getmtime(myPath) >= myStartTime - 1
    ]
    return sorted(myFiles)


def myRestoreRender(mySaved):
    myScene = mySaved["scene"]
    myRender = myScene.render

    try:
        myRender.image_settings.file_format = mySaved["file_format"]
        myRender.image_settings.color_mode = mySaved["color_mode"]
    except Exception as myError:
        print("Could not restore image format:", myError)

    try:
        myRender.ffmpeg.format = mySaved["ffmpeg_format"]
        myRender.ffmpeg.codec = mySaved["ffmpeg_codec"]
    except Exception as myError:
        print("Could not restore ffmpeg settings:", myError)

    myRender.filepath = mySaved["filepath"]
    myScene.frame_end = mySaved["frame_end"]
    myScene.frame_start = mySaved["frame_start"]
    myScene.frame_end = mySaved["frame_end"]
    myScene.frame_set(mySaved["frame_current"])


def myPrepareRender(myCommand, myIsMovie):
    myScene = bpy.context.scene
    myRender = myScene.render
    myPreset = myCommand.get("preset", "keep")

    myBase = myMakeRenderBase(myPreset, myIsMovie)

    mySaved = {
        "scene": myScene,
        "filepath": myRender.filepath,
        "frame_start": myScene.frame_start,
        "frame_end": myScene.frame_end,
        "frame_current": myScene.frame_current,
        "file_format": myRender.image_settings.file_format,
        "color_mode": myRender.image_settings.color_mode,
        "ffmpeg_format": myRender.ffmpeg.format,
        "ffmpeg_codec": myRender.ffmpeg.codec,
    }

    try:
        myRender.filepath = myBase

        if myIsMovie:
            myNewStart = int(myCommand.get("frame_start", myScene.frame_start))
            myNewEnd = int(myCommand.get("frame_end", myScene.frame_end))
            if myNewStart > myNewEnd:
                raise ValueError("frame_start must not be greater than frame_end")
            myScene.frame_start = myNewStart
            myScene.frame_end = myNewEnd
            myScene.frame_start = myNewStart

            myMovieFormat = myCommand.get("movie_format", "mp4")
            if myMovieFormat == "mp4":
                myRender.image_settings.file_format = "FFMPEG"
                myRender.image_settings.color_mode = "RGB"
                myRender.ffmpeg.format = "MPEG4"
                myRender.ffmpeg.codec = "H264"
            elif myMovieFormat == "png_sequence":
                if myRender.image_settings.file_format in myMovieFormats:
                    myRender.image_settings.file_format = "PNG"
            else:
                raise ValueError("movie_format must be mp4 or png_sequence")
        else:
            if myRender.image_settings.file_format in myMovieFormats:
                myRender.image_settings.file_format = "PNG"
            if myCommand.get("frame") is not None:
                myScene.frame_set(int(myCommand["frame"]))
    except Exception:
        myRestoreRender(mySaved)
        raise

    return {
        "saved": mySaved,
        "base": myBase,
        "preset": myPreset,
        "is_movie": myIsMovie,
        "start_time": time.time(),
    }


def myReplyResult(myCommand, myReply, myResult):
    myResult["action"] = myCommand.get("action")
    if myCommand.get("id") is not None:
        myResult["id"] = myCommand.get("id")
    myReply["result"] = myResult
    myReply["event"].set()


def myRemoveRenderHandlers():
    if myOnRenderComplete in bpy.app.handlers.render_complete:
        bpy.app.handlers.render_complete.remove(myOnRenderComplete)
    if myOnRenderCancel in bpy.app.handlers.render_cancel:
        bpy.app.handlers.render_cancel.remove(myOnRenderCancel)


def myFinishRender(myOk, myMessage):
    global myPendingRender

    myPending = myPendingRender
    if myPending is None:
        return

    myPendingRender = None
    myRemoveRenderHandlers()
    myRestoreRender(myPending["saved"])

    if myOk:
        myFiles = myFindRenderFiles(myPending["base"], myPending["start_time"])
        myResult = {
            "ok": True,
            "message": ("Movie" if myPending["is_movie"] else "Image") + " render finished",
            "preset": myPending["preset"],
            "output_base": bpy.path.abspath(myPending["base"]),
            "file_count": len(myFiles),
            "files": myFiles[:3] + (myFiles[-1:] if len(myFiles) > 3 else []),
        }
        if myFiles:
            myResult["folder"] = os.path.dirname(myFiles[0])
        else:
            myResult["warning"] = "Render finished but no output file was found at the output path"
    else:
        myResult = {"ok": False, "message": myMessage}

    myReplyResult(myPending["command"], myPending["reply"], myResult)


def myOnRenderComplete(*myArgs):
    myFinishRender(True, "")


def myOnRenderCancel(*myArgs):
    myFinishRender(False, "Render was cancelled")


def myStartRender(myCommand, myReply, myIsMovie):
    global myPendingRender

    if myPendingRender is not None:
        raise RuntimeError("A render is already running")

    myPending = myPrepareRender(myCommand, myIsMovie)
    myPending["command"] = myCommand
    myPending["reply"] = myReply
    myPendingRender = myPending

    try:
        myWindows = list(bpy.context.window_manager.windows)

        if myWindows:
            bpy.app.handlers.render_complete.append(myOnRenderComplete)
            bpy.app.handlers.render_cancel.append(myOnRenderCancel)
            with bpy.context.temp_override(window=myWindows[0], screen=myWindows[0].screen):
                myOpResult = bpy.ops.render.render(
                    "INVOKE_DEFAULT", animation=myIsMovie, write_still=not myIsMovie
                )
            if "RUNNING_MODAL" not in myOpResult:
                raise RuntimeError("Blender did not start the render")
        else:
            bpy.ops.render.render(animation=myIsMovie, write_still=not myIsMovie)
            myFinishRender(True, "")
    except Exception:
        myPendingRender = None
        myRemoveRenderHandlers()
        myRestoreRender(myPending["saved"])
        raise


# --------------------------------------------------
# v011 geometry: safe math expressions
# --------------------------------------------------

myMaxVertices = 200000
myMaxRequestBytes = 8 * 1024 * 1024

myMathFunctions = {
    "sin": math.sin, "cos": math.cos, "tan": math.tan,
    "asin": math.asin, "acos": math.acos, "atan": math.atan, "atan2": math.atan2,
    "sinh": math.sinh, "cosh": math.cosh, "tanh": math.tanh,
    "sqrt": math.sqrt, "exp": math.exp, "log": math.log, "pow": math.pow,
    "abs": abs, "min": min, "max": max, "floor": math.floor, "ceil": math.ceil,
    "radians": math.radians, "degrees": math.degrees,
}
myMathConstants = {"pi": math.pi, "e": math.e, "tau": math.tau}

myAllowedNodes = (
    ast.Expression, ast.BinOp, ast.UnaryOp, ast.Constant, ast.Name, ast.Call, ast.Load,
    ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.Mod, ast.FloorDiv, ast.USub, ast.UAdd,
)


class MY_FloatConstants(ast.NodeTransformer):
    # Turning every number into a float stops huge integer powers from freezing Blender
    def visit_Constant(self, myNode):
        if isinstance(myNode.value, bool) or not isinstance(myNode.value, (int, float)):
            raise ValueError("Only plain numbers are allowed in expressions")
        return ast.copy_location(ast.Constant(float(myNode.value)), myNode)


def myCompileExpression(myText, myVarNames):
    if not isinstance(myText, str) or not myText.strip():
        raise ValueError("Expression must be a non-empty string such as sin(x)*cos(y)")
    if len(myText) > 200:
        raise ValueError("Expression is longer than 200 characters")

    try:
        myTree = ast.parse(myText.strip(), mode="eval")
    except SyntaxError as myError:
        raise ValueError("Expression syntax error: " + str(myError.msg))

    for myNode in ast.walk(myTree):
        if not isinstance(myNode, myAllowedNodes):
            raise ValueError("Expression uses something that is not allowed: " + type(myNode).__name__)
        if isinstance(myNode, ast.Call):
            if not isinstance(myNode.func, ast.Name) or myNode.func.id not in myMathFunctions or myNode.keywords:
                raise ValueError("Expression can only call: " + ", ".join(myMathFunctions))
        if isinstance(myNode, ast.Name):
            if myNode.id not in myVarNames and myNode.id not in myMathFunctions and myNode.id not in myMathConstants:
                raise ValueError("Unknown name '" + myNode.id + "' in expression. Variables: " + ", ".join(myVarNames))

    myTree = ast.fix_missing_locations(MY_FloatConstants().visit(myTree))
    myCode = compile(myTree, "<expression>", "eval")

    def myRun(**myValues):
        myScope = dict(myMathConstants)
        myScope.update(myMathFunctions)
        myScope.update(myValues)
        return eval(myCode, {"__builtins__": {}}, myScope)

    return myRun


def myEvaluate(myFunction, **myValues):
    try:
        myOut = float(myFunction(**myValues))
    except (ArithmeticError, ValueError, TypeError) as myError:
        myWhere = ", ".join(myKey + "=" + str(round(myVal, 4)) for myKey, myVal in myValues.items())
        raise ValueError("Expression failed at " + myWhere + ": " + str(myError))
    if not math.isfinite(myOut):
        raise ValueError("Expression gave a non-finite number")
    return myOut


# --------------------------------------------------
# v011 geometry: parameter validation
# --------------------------------------------------

myTransformKeys = ("location", "rotation", "scale")


def myGetInt(myCommand, myKey, myDefault, myMin, myMax):
    myValue = myCommand.get(myKey, myDefault)
    if isinstance(myValue, bool) or not isinstance(myValue, (int, float)) or int(myValue) != myValue:
        raise ValueError(myKey + " must be a whole number")
    myValue = int(myValue)
    if myValue < myMin or myValue > myMax:
        raise ValueError(myKey + " must be between " + str(myMin) + " and " + str(myMax))
    return myValue


def myGetFloat(myCommand, myKey, myDefault, myMin=None, myMax=None):
    myValue = myCommand.get(myKey, myDefault)
    if isinstance(myValue, bool) or not isinstance(myValue, (int, float)) or not math.isfinite(myValue):
        raise ValueError(myKey + " must be a finite number")
    myValue = float(myValue)
    if myMin is not None and myValue < myMin:
        raise ValueError(myKey + " must be at least " + str(myMin))
    if myMax is not None and myValue > myMax:
        raise ValueError(myKey + " must be at most " + str(myMax))
    return myValue


def myGetBool(myCommand, myKey, myDefault):
    myValue = myCommand.get(myKey, myDefault)
    if not isinstance(myValue, bool):
        raise ValueError(myKey + " must be true or false")
    return myValue


def myGetChoice(myCommand, myKey, myDefault, myChoices):
    myValue = myCommand.get(myKey, myDefault)
    if myValue not in myChoices:
        raise ValueError(myKey + " must be one of: " + ", ".join(myChoices))
    return myValue


def myGetName(myCommand, myDefault):
    myName = str(myCommand.get("name", myDefault)).strip()
    return myName if myName else myDefault


def myParsePointList(myValue, myFieldName, myMaxCount=myMaxVertices):
    if not isinstance(myValue, list) or len(myValue) == 0:
        raise ValueError(myFieldName + " must be a non-empty list of [x, y, z] points")
    if len(myValue) > myMaxCount:
        raise ValueError(myFieldName + " can hold at most " + str(myMaxCount) + " points")
    myPoints = []
    for myIndex, myItem in enumerate(myValue):
        myPoints.append(tuple(myParseVec(myItem, myFieldName + "[" + str(myIndex) + "]")))
    return myPoints


def myParseIndex(myValue, myFieldName, myCount):
    if isinstance(myValue, bool) or not isinstance(myValue, (int, float)) or int(myValue) != myValue:
        raise ValueError(myFieldName + " must contain whole numbers")
    myValue = int(myValue)
    if myValue < 0 or myValue >= myCount:
        raise ValueError(myFieldName + " has index " + str(myValue) + " but the mesh has " + str(myCount) + " vertices (valid 0 to " + str(myCount - 1) + ")")
    return myValue


def myParseFaceList(myValue, myFieldName, myCount):
    if not isinstance(myValue, list) or len(myValue) == 0:
        raise ValueError(myFieldName + " must be a non-empty list of faces, each a list of vertex indexes")
    myFaces = []
    for myNumber, myFace in enumerate(myValue):
        myLabel = myFieldName + "[" + str(myNumber) + "]"
        if not isinstance(myFace, list) or len(myFace) < 3:
            raise ValueError(myLabel + " needs at least 3 vertex indexes")
        myIndexes = [myParseIndex(myItem, myLabel, myCount) for myItem in myFace]
        if len(set(myIndexes)) != len(myIndexes):
            raise ValueError(myLabel + " repeats a vertex index")
        myFaces.append(myIndexes)
    return myFaces


def myParsePairs(myValue, myFieldName, myCount):
    if not isinstance(myValue, list) or len(myValue) == 0:
        raise ValueError(myFieldName + " must be a non-empty list of [a, b] vertex index pairs")
    myPairs = []
    for myNumber, myPair in enumerate(myValue):
        myLabel = myFieldName + "[" + str(myNumber) + "]"
        if not isinstance(myPair, list) or len(myPair) != 2:
            raise ValueError(myLabel + " must be a pair [a, b]")
        myA = myParseIndex(myPair[0], myLabel, myCount)
        myB = myParseIndex(myPair[1], myLabel, myCount)
        if myA == myB:
            raise ValueError(myLabel + " connects a vertex to itself")
        myPairs.append((myA, myB))
    return myPairs


# --------------------------------------------------
# v011 geometry: mesh helpers
# --------------------------------------------------

def myRequireMeshObject(myObjectName):
    myObject = myRequireObject(myObjectName)
    if myObject.type != "MESH":
        raise ValueError(myObject.name + " is a " + myObject.type + ", not a MESH")
    return myObject


def myMeshCounts(myMesh):
    myOwner = bpy.context.view_layer.objects.active
    if myOwner is not None and myOwner.type == "MESH" and myOwner.data is myMesh and myOwner.mode == "EDIT":
        myOwner.update_from_editmode()
    return {"vertices": len(myMesh.vertices), "edges": len(myMesh.edges), "faces": len(myMesh.polygons)}


def myMeshResult(myObject, myMessage, myExtra=None):
    myResult = myObjectState(myObject)
    myResult.update(myMeshCounts(myObject.data))
    myResult["ok"] = True
    myResult["message"] = myMessage
    if myExtra:
        myResult.update(myExtra)
    return myResult


def myEnterObjectMode(myObject):
    if myObject.mode != "OBJECT":
        bpy.context.view_layer.objects.active = myObject
        bpy.ops.object.mode_set(mode="OBJECT")


def myGetCoords(myMesh):
    myFlat = [0.0] * (len(myMesh.vertices) * 3)
    if myFlat:
        myMesh.vertices.foreach_get("co", myFlat)
    return myFlat


def mySetCoords(myMesh, myFlat):
    myMesh.vertices.foreach_set("co", myFlat)
    myMesh.update()


def myFlatten(myPoints):
    return [myNum for myPoint in myPoints for myNum in myPoint]


def myAddMeshObject(myName, myVerts, myEdges, myFaces, myCommand):
    myBackToObjectMode()
    myMesh = bpy.data.meshes.new(myName)
    myMesh.from_pydata(myVerts, myEdges, myFaces)
    myMesh.update()
    myObject = bpy.data.objects.new(myName, myMesh)
    bpy.context.collection.objects.link(myObject)
    myApplyTransform(myObject, myCommand)
    mySelectObject(myObject)
    return myObject


def myOpenBMesh(myObject):
    if myObject.mode == "EDIT":
        return bmesh.from_edit_mesh(myObject.data), True
    myBm = bmesh.new()
    myBm.from_mesh(myObject.data)
    return myBm, False


def myCloseBMesh(myObject, myBm, myEditing):
    if myEditing:
        bmesh.update_edit_mesh(myObject.data)
    else:
        myBm.to_mesh(myObject.data)
        myBm.free()
        myObject.data.update()


def myResolveIndices(myMesh, mySpec, myFieldName):
    myCount = len(myMesh.vertices)
    if mySpec is None or mySpec == "all":
        return list(range(myCount))
    if mySpec == "none":
        return []
    if mySpec == "selected":
        myFlags = [False] * myCount
        if myCount:
            myMesh.vertices.foreach_get("select", myFlags)
        myChosen = [myIndex for myIndex, myFlag in enumerate(myFlags) if myFlag]
        if not myChosen:
            raise ValueError("No vertices are selected; use select_vertices first")
        return myChosen
    if isinstance(mySpec, list):
        return sorted(set(myParseIndex(myItem, myFieldName, myCount) for myItem in mySpec))
    raise ValueError(myFieldName + " must be a list of indexes, \"all\", \"selected\" or \"none\"")


def myCentroid(myFlat, myIndexes):
    if not myIndexes:
        return [0.0, 0.0, 0.0]
    myTotal = [0.0, 0.0, 0.0]
    for myIndex in myIndexes:
        for myAxis in range(3):
            myTotal[myAxis] += myFlat[myIndex * 3 + myAxis]
    return [myValue / len(myIndexes) for myValue in myTotal]


def myCopyMeshObject(mySource, myName):
    myMesh = mySource.data.copy()
    myMesh.name = myName
    myObject = bpy.data.objects.new(myName, myMesh)
    bpy.context.collection.objects.link(myObject)
    myObject.location = mySource.location
    myObject.rotation_euler = mySource.rotation_euler
    myObject.scale = mySource.scale
    return myObject


# --------------------------------------------------
# v011 geometry: shape builders (each returns vertices, edges, faces)
# --------------------------------------------------

def myBuildTorus(myMain, myTube, myMajor, myMinor, myIrregularity, mySeed):
    myRandom = random.Random(mySeed)
    myVerts = []
    for myI in range(myMajor):
        myU = 2 * math.pi * myI / myMajor
        for myJ in range(myMinor):
            myV = 2 * math.pi * myJ / myMinor
            myRadius = myTube
            if myIrregularity > 0:
                myRadius *= 1 + myIrregularity * myRandom.uniform(-1, 1)
            myRing = myMain + myRadius * math.cos(myV)
            myVerts.append((myRing * math.cos(myU), myRing * math.sin(myU), myRadius * math.sin(myV)))

    myFaces = []
    for myI in range(myMajor):
        myNextI = (myI + 1) % myMajor
        for myJ in range(myMinor):
            myNextJ = (myJ + 1) % myMinor
            myFaces.append([
                myI * myMinor + myJ,
                myNextI * myMinor + myJ,
                myNextI * myMinor + myNextJ,
                myI * myMinor + myNextJ,
            ])
    return myVerts, [], myFaces


def myBuildSphere(myRadius, mySegments, myRings):
    myVerts = [(0.0, 0.0, myRadius)]
    for myK in range(1, myRings):
        myPhi = math.pi * myK / myRings
        for myS in range(mySegments):
            myTheta = 2 * math.pi * myS / mySegments
            myVerts.append((
                myRadius * math.sin(myPhi) * math.cos(myTheta),
                myRadius * math.sin(myPhi) * math.sin(myTheta),
                myRadius * math.cos(myPhi),
            ))
    myVerts.append((0.0, 0.0, -myRadius))

    myBottom = len(myVerts) - 1
    myFaces = []
    for myS in range(mySegments):
        myNext = (myS + 1) % mySegments
        myFaces.append([0, 1 + myS, 1 + myNext])

    for myK in range(myRings - 2):
        myRowA = 1 + myK * mySegments
        myRowB = myRowA + mySegments
        for myS in range(mySegments):
            myNext = (myS + 1) % mySegments
            myFaces.append([myRowA + myS, myRowB + myS, myRowB + myNext, myRowA + myNext])

    myLast = 1 + (myRings - 2) * mySegments
    for myS in range(mySegments):
        myNext = (myS + 1) % mySegments
        myFaces.append([myBottom, myLast + myNext, myLast + myS])
    return myVerts, [], myFaces


def myBuildCylinder(myRadius, myHeight, mySegments, myCaps):
    myHalf = myHeight / 2.0
    myVerts = []
    for myZ in (-myHalf, myHalf):
        for myS in range(mySegments):
            myTheta = 2 * math.pi * myS / mySegments
            myVerts.append((myRadius * math.cos(myTheta), myRadius * math.sin(myTheta), myZ))

    myFaces = []
    for myS in range(mySegments):
        myNext = (myS + 1) % mySegments
        myFaces.append([myS, myNext, mySegments + myNext, mySegments + myS])

    if myCaps:
        myFaces.append(list(range(mySegments, 2 * mySegments)))
        myFaces.append(list(reversed(range(0, mySegments))))
    return myVerts, [], myFaces


def myBuildGrid(myWidth, myHeight, myNx, myNy, myExpression):
    myFunction = myCompileExpression(myExpression, ("x", "y")) if myExpression else None
    myCols = myNx + 1
    myRows = myNy + 1
    myVerts = []
    for myJ in range(myRows):
        myY = -myHeight / 2.0 + myHeight * myJ / myNy
        for myI in range(myCols):
            myX = -myWidth / 2.0 + myWidth * myI / myNx
            myZ = myEvaluate(myFunction, x=myX, y=myY) if myFunction else 0.0
            myVerts.append((myX, myY, myZ))

    myFaces = []
    for myJ in range(myNy):
        for myI in range(myNx):
            myA = myJ * myCols + myI
            myFaces.append([myA, myA + 1, myA + myCols + 1, myA + myCols])
    return myVerts, [], myFaces


def myGeneratePoints(myCommand):
    myShape = myGetChoice(myCommand, "shape", "random", ("random", "sphere", "torus", "function"))
    myCount = myGetInt(myCommand, "count", 500, 1, myMaxVertices)
    mySeed = myGetInt(myCommand, "seed", 1, 0, 1000000)
    myRandom = random.Random(mySeed)
    myPoints = []

    if myShape == "random":
        myHalf = myGetFloat(myCommand, "size", 4.0, 0.0001) / 2.0
        for myIndex in range(myCount):
            myPoints.append((myRandom.uniform(-myHalf, myHalf), myRandom.uniform(-myHalf, myHalf), myRandom.uniform(-myHalf, myHalf)))

    elif myShape == "sphere":
        myRadius = myGetFloat(myCommand, "radius", 1.0, 0.0001)
        myGolden = math.pi * (3 - math.sqrt(5))
        for myIndex in range(myCount):
            myZ = 1 - 2 * (myIndex + 0.5) / myCount
            myRing = math.sqrt(max(0.0, 1 - myZ * myZ))
            myTheta = myGolden * myIndex
            myPoints.append((myRadius * myRing * math.cos(myTheta), myRadius * myRing * math.sin(myTheta), myRadius * myZ))

    elif myShape == "torus":
        myMain = myGetFloat(myCommand, "main_radius", 1.0, 0.0001)
        myTube = myGetFloat(myCommand, "tube_radius", 0.3, 0.0001)
        for myIndex in range(myCount):
            myU = myRandom.uniform(0, 2 * math.pi)
            myV = myRandom.uniform(0, 2 * math.pi)
            myRing = myMain + myTube * math.cos(myV)
            myPoints.append((myRing * math.cos(myU), myRing * math.sin(myU), myTube * math.sin(myV)))

    else:
        myFunction = myCompileExpression(myCommand.get("expression", "sin(x)*cos(y)"), ("x", "y"))
        myXMin = myGetFloat(myCommand, "x_min", -3.0)
        myXMax = myGetFloat(myCommand, "x_max", 3.0)
        myYMin = myGetFloat(myCommand, "y_min", -3.0)
        myYMax = myGetFloat(myCommand, "y_max", 3.0)
        if myXMax <= myXMin or myYMax <= myYMin:
            raise ValueError("x_max must be greater than x_min and y_max greater than y_min")
        myN = max(2, int(math.ceil(math.sqrt(myCount))))
        for myJ in range(myN):
            myY = myYMin + (myYMax - myYMin) * myJ / (myN - 1)
            for myI in range(myN):
                myX = myXMin + (myXMax - myXMin) * myI / (myN - 1)
                myPoints.append((myX, myY, myEvaluate(myFunction, x=myX, y=myY)))
        myPoints = myPoints[:myCount]

    return myPoints


# --------------------------------------------------
# v011 geometry commands: creation
# --------------------------------------------------

def myCmdCreatePointCloud(myCommand):
    myHasPoints = myCommand.get("points") is not None
    myHasShape = myCommand.get("shape") is not None
    if myHasPoints == myHasShape:
        raise ValueError("Give either points (a list of [x, y, z]) or shape (random, sphere, torus or function), not both and not neither")

    if myHasPoints:
        myPoints = myParsePointList(myCommand["points"], "points")
    else:
        myPoints = myGeneratePoints(myCommand)

    myName = myGetName(myCommand, "PointCloud")
    myObject = myAddMeshObject(myName, myPoints, [], [], myCommand)
    return myMeshResult(myObject, "Created point cloud " + myObject.name + " with " + str(len(myPoints)) + " vertices")


def myCmdCreateMesh(myCommand):
    myVerts = myParsePointList(myCommand["vertices"], "vertices")
    myEdges = []
    if myCommand.get("edges") is not None:
        myEdges = [list(myPair) for myPair in myParsePairs(myCommand["edges"], "edges", len(myVerts))]
    myFaces = []
    if myCommand.get("faces") is not None:
        myFaces = myParseFaceList(myCommand["faces"], "faces", len(myVerts))

    myName = myGetName(myCommand, "Mesh")
    myObject = myAddMeshObject(myName, myVerts, myEdges, myFaces, myCommand)
    return myMeshResult(myObject, "Created mesh " + myObject.name)


def myCmdCreateObject(myCommand):
    myName = myGetName(myCommand, "Object")
    myObject = myAddMeshObject(myName, [], [], [], myCommand)
    return myMeshResult(myObject, "Created empty mesh object " + myObject.name)


def myCmdCreateTorus(myCommand):
    myMain = myGetFloat(myCommand, "main_radius", 1.0, 0.0001)
    myTube = myGetFloat(myCommand, "tube_radius", 0.3, 0.0001)
    myMajor = myGetInt(myCommand, "major_segments", 32, 3, 512)
    myMinor = myGetInt(myCommand, "minor_segments", 16, 3, 512)
    myIrregularity = myGetFloat(myCommand, "irregularity", 0.0, 0.0, 0.9)
    mySeed = myGetInt(myCommand, "seed", 1, 0, 1000000)

    myVerts, myEdges, myFaces = myBuildTorus(myMain, myTube, myMajor, myMinor, myIrregularity, mySeed)
    myObject = myAddMeshObject(myGetName(myCommand, "Torus"), myVerts, myEdges, myFaces, myCommand)
    myFixNormals(myObject)
    return myMeshResult(myObject, "Created torus " + myObject.name)


def myCmdCreateSphere(myCommand):
    myRadius = myGetFloat(myCommand, "radius", 1.0, 0.0001)
    mySegments = myGetInt(myCommand, "segments", 32, 3, 512)
    myRings = myGetInt(myCommand, "rings", 16, 2, 512)

    myVerts, myEdges, myFaces = myBuildSphere(myRadius, mySegments, myRings)
    myObject = myAddMeshObject(myGetName(myCommand, "Sphere"), myVerts, myEdges, myFaces, myCommand)
    myFixNormals(myObject)
    return myMeshResult(myObject, "Created sphere " + myObject.name)


def myCmdCreateCylinder(myCommand):
    myRadius = myGetFloat(myCommand, "radius", 1.0, 0.0001)
    myHeight = myGetFloat(myCommand, "height", 2.0, 0.0001)
    mySegments = myGetInt(myCommand, "segments", 32, 3, 1024)
    myCaps = myGetBool(myCommand, "caps", True)

    myVerts, myEdges, myFaces = myBuildCylinder(myRadius, myHeight, mySegments, myCaps)
    myObject = myAddMeshObject(myGetName(myCommand, "Cylinder"), myVerts, myEdges, myFaces, myCommand)
    if myCaps:
        myFixNormals(myObject)
    return myMeshResult(myObject, "Created cylinder " + myObject.name)


def myCmdCreateGrid(myCommand):
    myWidth = myGetFloat(myCommand, "width", 4.0, 0.0001)
    myHeight = myGetFloat(myCommand, "height", 4.0, 0.0001)
    myNx = myGetInt(myCommand, "x_subdivisions", 10, 1, 500)
    myNy = myGetInt(myCommand, "y_subdivisions", 10, 1, 500)
    myExpression = myCommand.get("z_function")

    if (myNx + 1) * (myNy + 1) > myMaxVertices:
        raise ValueError("Grid would have more than " + str(myMaxVertices) + " vertices")

    myVerts, myEdges, myFaces = myBuildGrid(myWidth, myHeight, myNx, myNy, myExpression)
    myObject = myAddMeshObject(myGetName(myCommand, "Grid"), myVerts, myEdges, myFaces, myCommand)
    return myMeshResult(myObject, "Created grid " + myObject.name)


def myFixNormals(myObject):
    myBm = bmesh.new()
    myBm.from_mesh(myObject.data)
    bmesh.ops.recalc_face_normals(myBm, faces=myBm.faces[:])
    myBm.to_mesh(myObject.data)
    myBm.free()
    myObject.data.update()


# --------------------------------------------------
# v011 geometry commands: inspect and clear
# --------------------------------------------------

def myCmdGetMeshStats(myCommand):
    myObject = myRequireMeshObject(myCommand["object"])
    myMesh = myObject.data
    myFlat = myGetCoords(myMesh)
    myExtra = {}
    if myFlat:
        myExtra["bounds_min"] = [round(min(myFlat[myAxis::3]), 5) for myAxis in range(3)]
        myExtra["bounds_max"] = [round(max(myFlat[myAxis::3]), 5) for myAxis in range(3)]
        myFlags = [False] * len(myMesh.vertices)
        myMesh.vertices.foreach_get("select", myFlags)
        myExtra["selected_vertices"] = sum(1 for myFlag in myFlags if myFlag)
    return myMeshResult(myObject, "Mesh statistics for " + myObject.name, myExtra)


def myCmdGetVertices(myCommand):
    myObject = myRequireMeshObject(myCommand["object"])
    myMesh = myObject.data
    myTotal = len(myMesh.vertices)
    myStart = myGetInt(myCommand, "start", 0, 0, max(0, myTotal))
    myCount = myGetInt(myCommand, "count", 100, 1, 5000)
    myFlat = myGetCoords(myMesh)
    myStop = min(myTotal, myStart + myCount)
    myItems = [[round(myFlat[myI * 3 + myA], 5) for myA in range(3)] for myI in range(myStart, myStop)]
    return myMeshResult(myObject, "Returned " + str(len(myItems)) + " vertices", {"start": myStart, "returned": len(myItems), "points": myItems})


def myCmdClearMesh(myCommand):
    myObject = myRequireMeshObject(myCommand["object"])
    myEnterObjectMode(myObject)
    myObject.data.clear_geometry()
    myObject.data.update()
    return myMeshResult(myObject, "Cleared all geometry from " + myObject.name)


# --------------------------------------------------
# v011 geometry commands: vertices
# --------------------------------------------------

def myCmdAddVertices(myCommand):
    myObject = myRequireMeshObject(myCommand["object"])
    myPoints = myParsePointList(myCommand["vertices"], "vertices")
    myMethod = myGetChoice(myCommand, "method", "mesh", ("mesh", "bmesh"))

    if myMethod == "mesh":
        myEnterObjectMode(myObject)
        myMesh = myObject.data
        myOld = myGetCoords(myMesh)
        myMesh.vertices.add(len(myPoints))
        mySetCoords(myMesh, myOld + myFlatten(myPoints))
    else:
        myBm, myEditing = myOpenBMesh(myObject)
        for myPoint in myPoints:
            bmesh.ops.create_vert(myBm, co=myPoint)
        myCloseBMesh(myObject, myBm, myEditing)

    return myMeshResult(myObject, "Added " + str(len(myPoints)) + " vertices to " + myObject.name, {"method": myMethod})


def myCmdSetVertex(myCommand):
    myObject = myRequireMeshObject(myCommand["object"])
    myEnterObjectMode(myObject)
    myMesh = myObject.data
    myIndex = myParseIndex(myCommand["index"], "index", len(myMesh.vertices))
    myMesh.vertices[myIndex].co = myParseVec(myCommand["position"], "position")
    myMesh.update()
    return myMeshResult(myObject, "Set vertex " + str(myIndex), {"position": [round(myValue, 5) for myValue in myMesh.vertices[myIndex].co]})


def myCmdMoveVertices(myCommand):
    myObject = myRequireMeshObject(myCommand["object"])
    myEnterObjectMode(myObject)
    myMesh = myObject.data
    myOffset = myParseVec(myCommand["offset"], "offset")
    myIndexes = myResolveIndices(myMesh, myCommand.get("indices"), "indices")
    myFlat = myGetCoords(myMesh)
    for myIndex in myIndexes:
        for myAxis in range(3):
            myFlat[myIndex * 3 + myAxis] += myOffset[myAxis]
    mySetCoords(myMesh, myFlat)
    return myMeshResult(myObject, "Moved " + str(len(myIndexes)) + " vertices", {"affected": len(myIndexes)})


def myCmdScaleVertices(myCommand):
    myObject = myRequireMeshObject(myCommand["object"])
    myEnterObjectMode(myObject)
    myMesh = myObject.data
    myScale = myParseVec(myCommand["scale"], "scale")
    myIndexes = myResolveIndices(myMesh, myCommand.get("indices"), "indices")
    myFlat = myGetCoords(myMesh)
    myCenter = myParseVec(myCommand["center"], "center") if myCommand.get("center") is not None else myCentroid(myFlat, myIndexes)
    for myIndex in myIndexes:
        for myAxis in range(3):
            myPos = myIndex * 3 + myAxis
            myFlat[myPos] = myCenter[myAxis] + (myFlat[myPos] - myCenter[myAxis]) * myScale[myAxis]
    mySetCoords(myMesh, myFlat)
    return myMeshResult(myObject, "Scaled " + str(len(myIndexes)) + " vertices", {"affected": len(myIndexes), "center": [round(myValue, 5) for myValue in myCenter]})


def myCmdRotateVertices(myCommand):
    myObject = myRequireMeshObject(myCommand["object"])
    myEnterObjectMode(myObject)
    myMesh = myObject.data
    myRotation = myParseVec(myCommand["rotation"], "rotation")
    myIndexes = myResolveIndices(myMesh, myCommand.get("indices"), "indices")
    myFlat = myGetCoords(myMesh)
    myCenter = myParseVec(myCommand["center"], "center") if myCommand.get("center") is not None else myCentroid(myFlat, myIndexes)
    myMatrix = mathutils.Euler(myRotation, "XYZ").to_matrix()
    myCenterVec = mathutils.Vector(myCenter)
    for myIndex in myIndexes:
        myPoint = mathutils.Vector(myFlat[myIndex * 3:myIndex * 3 + 3])
        myNew = myMatrix @ (myPoint - myCenterVec) + myCenterVec
        myFlat[myIndex * 3:myIndex * 3 + 3] = [myNew.x, myNew.y, myNew.z]
    mySetCoords(myMesh, myFlat)
    return myMeshResult(myObject, "Rotated " + str(len(myIndexes)) + " vertices", {"affected": len(myIndexes), "center": [round(myValue, 5) for myValue in myCenter]})


def myCmdSelectVertices(myCommand):
    myObject = myRequireMeshObject(myCommand["object"])
    myEnterObjectMode(myObject)
    myMesh = myObject.data
    myMode = myGetChoice(myCommand, "mode", "set", ("set", "add", "remove"))
    myCount = len(myMesh.vertices)
    myChosen = set(myResolveIndices(myMesh, myCommand["indices"], "indices"))

    myFlags = [False] * myCount
    if myCount:
        myMesh.vertices.foreach_get("select", myFlags)
    for myIndex in range(myCount):
        if myMode == "set":
            myFlags[myIndex] = myIndex in myChosen
        elif myMode == "add" and myIndex in myChosen:
            myFlags[myIndex] = True
        elif myMode == "remove" and myIndex in myChosen:
            myFlags[myIndex] = False
    if myCount:
        myMesh.vertices.foreach_set("select", myFlags)
    myMesh.update()
    return myMeshResult(myObject, "Selection updated", {"selected_vertices": sum(1 for myFlag in myFlags if myFlag)})


# --------------------------------------------------
# v011 geometry commands: edges
# --------------------------------------------------

def myAddEdges(myObject, myPairs):
    myEnterObjectMode(myObject)
    myMesh = myObject.data
    myOldFlat = [0] * (len(myMesh.edges) * 2)
    if myOldFlat:
        myMesh.edges.foreach_get("vertices", myOldFlat)
    myExisting = set()
    for myI in range(0, len(myOldFlat), 2):
        myExisting.add((min(myOldFlat[myI], myOldFlat[myI + 1]), max(myOldFlat[myI], myOldFlat[myI + 1])))

    myNew = []
    for myA, myB in myPairs:
        myKey = (min(myA, myB), max(myA, myB))
        if myKey not in myExisting:
            myExisting.add(myKey)
            myNew.append(myKey)

    if myNew:
        myMesh.edges.add(len(myNew))
        myMesh.edges.foreach_set("vertices", myOldFlat + [myNum for myPair in myNew for myNum in myPair])
        myMesh.update()
    return len(myNew), len(myPairs) - len(myNew)


def myCmdConnectVertices(myCommand):
    myObject = myRequireMeshObject(myCommand["object"])
    myHasPairs = myCommand.get("pairs") is not None
    myUseSelected = myGetBool(myCommand, "use_selected", False)
    if myHasPairs == myUseSelected:
        raise ValueError("Give either pairs or use_selected true, not both and not neither")

    myEnterObjectMode(myObject)
    if myHasPairs:
        myPairs = myParsePairs(myCommand["pairs"], "pairs", len(myObject.data.vertices))
    else:
        myPicked = myResolveIndices(myObject.data, "selected", "indices")
        if len(myPicked) != 2:
            raise ValueError("use_selected needs exactly 2 selected vertices but " + str(len(myPicked)) + " are selected")
        myPairs = [(myPicked[0], myPicked[1])]

    myAdded, mySkipped = myAddEdges(myObject, myPairs)
    return myMeshResult(myObject, "Added " + str(myAdded) + " edges", {"added": myAdded, "skipped_existing": mySkipped})


def myCmdGenerateNeighborEdges(myCommand):
    myObject = myRequireMeshObject(myCommand["object"])
    myEnterObjectMode(myObject)
    myMesh = myObject.data
    myCount = len(myMesh.vertices)
    if myCount < 2:
        raise ValueError("The mesh needs at least 2 vertices")
    if myCount > 50000:
        raise ValueError("generate_neighbor_edges supports up to 50000 vertices")

    myNeighbors = myGetInt(myCommand, "neighbors", 3, 1, 20)
    myMaxDistance = myGetFloat(myCommand, "max_distance", 0.0, 0.0) if myCommand.get("max_distance") is not None else None

    myFlat = myGetCoords(myMesh)
    myTree = myKdTreeTools.KDTree(myCount)
    for myIndex in range(myCount):
        myTree.insert(myFlat[myIndex * 3:myIndex * 3 + 3], myIndex)
    myTree.balance()

    myPairs = []
    for myIndex in range(myCount):
        myFound = myTree.find_n(myFlat[myIndex * 3:myIndex * 3 + 3], myNeighbors + 1)
        for myCo, myOther, myDistance in myFound:
            if myOther == myIndex:
                continue
            if myMaxDistance is not None and myDistance > myMaxDistance:
                continue
            myPairs.append((myIndex, myOther))

    if not myPairs:
        return myMeshResult(myObject, "No neighbor pairs were found", {"added": 0, "skipped_existing": 0})

    myAdded, mySkipped = myAddEdges(myObject, myPairs)
    return myMeshResult(myObject, "Added " + str(myAdded) + " neighbor edges", {"added": myAdded, "skipped_existing": mySkipped})


# --------------------------------------------------
# v011 geometry commands: faces
# --------------------------------------------------

def myAppendFaces(myObject, myFaces):
    myBm, myEditing = myOpenBMesh(myObject)
    myBm.verts.ensure_lookup_table()
    myAdded = 0
    mySkipped = 0
    for myFace in myFaces:
        try:
            myBm.faces.new([myBm.verts[myIndex] for myIndex in myFace])
            myAdded += 1
        except ValueError:
            mySkipped += 1
    myCloseBMesh(myObject, myBm, myEditing)
    return myAdded, mySkipped


def myCmdCreateFace(myCommand):
    myObject = myRequireMeshObject(myCommand["object"])
    myHasIndices = myCommand.get("indices") is not None
    myUseSelected = myGetBool(myCommand, "use_selected", False)
    if myHasIndices == myUseSelected:
        raise ValueError("Give either indices or use_selected true, not both and not neither")

    myEnterObjectMode(myObject)
    myCount = len(myObject.data.vertices)
    if myHasIndices:
        myFace = myParseFaceList([myCommand["indices"]], "indices", myCount)[0]
    else:
        myFace = myResolveIndices(myObject.data, "selected", "indices")
        if len(myFace) < 3:
            raise ValueError("use_selected needs at least 3 selected vertices")

    myAdded, mySkipped = myAppendFaces(myObject, [myFace])
    if myAdded == 0:
        raise ValueError("That face already exists or cannot be built from those vertices")
    return myMeshResult(myObject, "Created a face with " + str(len(myFace)) + " vertices", {"added": myAdded})


def myCmdCreateFaces(myCommand):
    myObject = myRequireMeshObject(myCommand["object"])
    myEnterObjectMode(myObject)
    myFaces = myParseFaceList(myCommand["faces"], "faces", len(myObject.data.vertices))
    myAdded, mySkipped = myAppendFaces(myObject, myFaces)
    return myMeshResult(myObject, "Added " + str(myAdded) + " faces", {"added": myAdded, "skipped_existing": mySkipped})


def myCmdGenerateGridFaces(myCommand):
    myObject = myRequireMeshObject(myCommand["object"])
    myEnterObjectMode(myObject)
    myCols = myGetInt(myCommand, "columns", 2, 2, 100000)
    myRows = myGetInt(myCommand, "rows", 2, 2, 100000)
    mySplit = myGetChoice(myCommand, "split", "quads", ("quads", "triangles"))

    if myCols * myRows > len(myObject.data.vertices):
        raise ValueError("columns x rows is " + str(myCols * myRows) + " but the mesh has only " + str(len(myObject.data.vertices)) + " vertices")

    myFaces = []
    for myJ in range(myRows - 1):
        for myI in range(myCols - 1):
            myA = myJ * myCols + myI
            myB = myA + 1
            myC = myA + myCols + 1
            myD = myA + myCols
            if mySplit == "quads":
                myFaces.append([myA, myB, myC, myD])
            else:
                myFaces.append([myA, myB, myC])
                myFaces.append([myA, myC, myD])

    myAdded, mySkipped = myAppendFaces(myObject, myFaces)
    return myMeshResult(myObject, "Added " + str(myAdded) + " grid faces", {"added": myAdded, "skipped_existing": mySkipped})


# --------------------------------------------------
# v011 geometry commands: BMesh operations
# --------------------------------------------------

def myCmdTriangulateMesh(myCommand):
    myObject = myRequireMeshObject(myCommand["object"])
    myQuad = myGetChoice(myCommand, "quad_method", "BEAUTY", ("BEAUTY", "FIXED", "FIXED_ALTERNATE", "SHORTEST_DIAGONAL", "LONGEST_DIAGONAL"))
    myNgon = myGetChoice(myCommand, "ngon_method", "BEAUTY", ("BEAUTY", "EAR_CLIP"))
    myBefore = len(myObject.data.polygons)

    myBm, myEditing = myOpenBMesh(myObject)
    bmesh.ops.triangulate(myBm, faces=myBm.faces[:], quad_method=myQuad, ngon_method=myNgon)
    myCloseBMesh(myObject, myBm, myEditing)
    return myMeshResult(myObject, "Triangulated " + myObject.name, {"faces_before": myBefore})


def myCmdRecalculateNormals(myCommand):
    myObject = myRequireMeshObject(myCommand["object"])
    myInside = myGetBool(myCommand, "inside", False)

    myBm, myEditing = myOpenBMesh(myObject)
    bmesh.ops.recalc_face_normals(myBm, faces=myBm.faces[:])
    if myInside:
        bmesh.ops.reverse_faces(myBm, faces=myBm.faces[:])
    myCloseBMesh(myObject, myBm, myEditing)
    return myMeshResult(myObject, "Recalculated normals " + ("pointing inside" if myInside else "pointing outside"))


def myMergeByDistance(myObject, myDistance):
    myBefore = len(myObject.data.vertices)
    myBm, myEditing = myOpenBMesh(myObject)
    bmesh.ops.remove_doubles(myBm, verts=myBm.verts[:], dist=myDistance)
    myCloseBMesh(myObject, myBm, myEditing)
    return myBefore - len(myObject.data.vertices)


def myCmdMergeVertices(myCommand):
    myObject = myRequireMeshObject(myCommand["object"])
    myDistance = myGetFloat(myCommand, "distance", 0.0001, 0.0)
    myRemoved = myMergeByDistance(myObject, myDistance)
    return myMeshResult(myObject, "Merged vertices closer than " + str(myDistance), {"removed_vertices": myRemoved})


def myCmdRemoveDuplicateVertices(myCommand):
    myObject = myRequireMeshObject(myCommand["object"])
    myRemoved = myMergeByDistance(myObject, 0.000001)
    return myMeshResult(myObject, "Removed duplicate vertices", {"removed_vertices": myRemoved})


def myCmdCreateFaceFromSelected(myCommand):
    myObject = myRequireMeshObject(myCommand["object"])
    myEnterObjectMode(myObject)
    myCount = len(myObject.data.vertices)

    if myCommand.get("indices") is not None:
        myPicked = myParseFaceList([myCommand["indices"]], "indices", myCount)[0]
    else:
        myPicked = myResolveIndices(myObject.data, "selected", "indices")
    if len(myPicked) < 3:
        raise ValueError("At least 3 vertices are needed to make a face")

    myBm, myEditing = myOpenBMesh(myObject)
    myBm.verts.ensure_lookup_table()
    myVerts = [myBm.verts[myIndex] for myIndex in myPicked]
    myMade = bmesh.ops.contextual_create(myBm, geom=myVerts)
    myFaceCount = len(myMade.get("faces", []))
    myCloseBMesh(myObject, myBm, myEditing)
    if myFaceCount == 0:
        raise ValueError("BMesh could not make a face (it may already exist)")
    return myMeshResult(myObject, "Created " + str(myFaceCount) + " face(s) from " + str(len(myPicked)) + " vertices", {"added": myFaceCount})


# --------------------------------------------------
# v011 geometry commands: surface reconstruction
# --------------------------------------------------

def myAxisIndexes(myAxis):
    # Returns the two axes that stay flat and the axis that is dropped
    return {"z": (0, 1, 2), "y": (0, 2, 1), "x": (1, 2, 0)}[myAxis]


def myPointsFromObject(myObject, myMinimum):
    myFlat = myGetCoords(myObject.data)
    myPoints = [tuple(myFlat[myI:myI + 3]) for myI in range(0, len(myFlat), 3)]
    if len(myPoints) < myMinimum:
        raise ValueError(myObject.name + " needs at least " + str(myMinimum) + " vertices")
    return myPoints


def myReconstructDelaunay(myPoints, myAxis):
    myU, myV, myDrop = myAxisIndexes(myAxis)
    myFlat2d = [mathutils.Vector((myPoint[myU], myPoint[myV])) for myPoint in myPoints]
    myOut = myGeometryTools.delaunay_2d_cdt(myFlat2d, [], [], 0, 0.000001)
    myOutFaces = myOut[2]
    myOrigVerts = myOut[3]
    myMap = {}
    for myNewIndex, myOrigList in enumerate(myOrigVerts):
        if myOrigList:
            myMap[myNewIndex] = myOrigList[0]
    myFaces = []
    for myFace in myOutFaces:
        if all(myIndex in myMap for myIndex in myFace):
            myFaces.append([myMap[myIndex] for myIndex in myFace])
    if not myFaces:
        raise ValueError("Delaunay found no triangles; the points may all lie on one line")
    return list(myPoints), myFaces


def myReconstructHeightfield(myPoints, myAxis, myCols, myRows):
    myU, myV, myDrop = myAxisIndexes(myAxis)
    myMinU = min(myPoint[myU] for myPoint in myPoints)
    myMaxU = max(myPoint[myU] for myPoint in myPoints)
    myMinV = min(myPoint[myV] for myPoint in myPoints)
    myMaxV = max(myPoint[myV] for myPoint in myPoints)
    if myMaxU == myMinU or myMaxV == myMinV:
        raise ValueError("The points have no spread across the grid axes")

    mySums = {}
    for myPoint in myPoints:
        myI = min(myCols - 1, int((myPoint[myU] - myMinU) / (myMaxU - myMinU) * myCols))
        myJ = min(myRows - 1, int((myPoint[myV] - myMinV) / (myMaxV - myMinV) * myRows))
        myOld = mySums.get((myI, myJ), (0.0, 0))
        mySums[(myI, myJ)] = (myOld[0] + myPoint[myDrop], myOld[1] + 1)

    myHeights = {}
    for myJ in range(myRows):
        for myI in range(myCols):
            if (myI, myJ) in mySums:
                myHeights[(myI, myJ)] = mySums[(myI, myJ)][0] / mySums[(myI, myJ)][1]
            else:
                myFound = None
                for myRing in range(1, max(myCols, myRows)):
                    myValues = []
                    for myDj in range(-myRing, myRing + 1):
                        for myDi in range(-myRing, myRing + 1):
                            if max(abs(myDi), abs(myDj)) == myRing and (myI + myDi, myJ + myDj) in mySums:
                                myCell = mySums[(myI + myDi, myJ + myDj)]
                                myValues.append(myCell[0] / myCell[1])
                    if myValues:
                        myFound = sum(myValues) / len(myValues)
                        break
                myHeights[(myI, myJ)] = myFound if myFound is not None else 0.0

    myVerts = []
    for myJ in range(myRows):
        for myI in range(myCols):
            myCoord = [0.0, 0.0, 0.0]
            myCoord[myU] = myMinU + (myMaxU - myMinU) * (myI + 0.5) / myCols
            myCoord[myV] = myMinV + (myMaxV - myMinV) * (myJ + 0.5) / myRows
            myCoord[myDrop] = myHeights[(myI, myJ)]
            myVerts.append(tuple(myCoord))

    myFaces = []
    for myJ in range(myRows - 1):
        for myI in range(myCols - 1):
            myA = myJ * myCols + myI
            myFaces.append([myA, myA + 1, myA + myCols + 1, myA + myCols])
    return myVerts, myFaces


def myRequireOpen3d():
    try:
        import open3d
        return open3d
    except ImportError:
        raise RuntimeError(
            "This method needs the external library open3d, which is not installed in Blender's Python. "
            "Install it from Blender's Python console with: import sys, subprocess; "
            "subprocess.check_call([sys.executable, '-m', 'pip', 'install', 'open3d']) "
            "then restart Blender. The built-in methods delaunay_2d, grid_heightfield, convex_hull and voxel_remesh need nothing extra."
        )


def myReconstructOpen3d(myPoints, myMethod, myDepth):
    myO3d = myRequireOpen3d()
    myCloud = myO3d.geometry.PointCloud()
    myCloud.points = myO3d.utility.Vector3dVector(myPoints)
    myCloud.estimate_normals()
    if myMethod == "open3d_poisson":
        myMeshOut, myDensities = myO3d.geometry.TriangleMesh.create_from_point_cloud_poisson(myCloud, depth=myDepth)
    else:
        myDistances = myCloud.compute_nearest_neighbor_distance()
        myAverage = sum(myDistances) / len(myDistances)
        myRadii = myO3d.utility.DoubleVector([myAverage * 1.5, myAverage * 3, myAverage * 6])
        myMeshOut = myO3d.geometry.TriangleMesh.create_from_point_cloud_ball_pivoting(myCloud, myRadii)
    myVerts = [tuple(myRow) for myRow in myMeshOut.vertices]
    myFaces = [list(map(int, myRow)) for myRow in myMeshOut.triangles]
    if not myFaces:
        raise ValueError("open3d produced no triangles from these points")
    return myVerts, myFaces


def myCmdReconstructSurface(myCommand):
    mySource = myRequireMeshObject(myCommand["object"])
    myMethod = myGetChoice(myCommand, "method", "delaunay_2d", (
        "delaunay_2d", "grid_heightfield", "convex_hull", "voxel_remesh", "open3d_poisson", "open3d_ball_pivoting"))
    myAxis = myGetChoice(myCommand, "axis", "z", ("x", "y", "z"))
    myName = myGetName(myCommand, mySource.name + "_surface")
    myEnterObjectMode(mySource)

    if myMethod == "delaunay_2d":
        myPoints = myPointsFromObject(mySource, 3)
        myVerts, myFaces = myReconstructDelaunay(myPoints, myAxis)
        myNote = "2D Delaunay flattens the points along the " + myAxis + " axis, so it only suits sheet-like point sets (terrain, waves), not closed 3D shapes."

    elif myMethod == "grid_heightfield":
        myCols = myGetInt(myCommand, "grid_columns", 20, 2, 500)
        myRows = myGetInt(myCommand, "grid_rows", 20, 2, 500)
        myPoints = myPointsFromObject(mySource, 3)
        myVerts, myFaces = myReconstructHeightfield(myPoints, myAxis, myCols, myRows)
        myNote = "Heightfield averages the points in each grid cell along the " + myAxis + " axis. It only suits sheet-like point sets."

    elif myMethod == "convex_hull":
        myPoints = myPointsFromObject(mySource, 4)
        myBm = bmesh.new()
        for myPoint in myPoints:
            myBm.verts.new(myPoint)
        myResult = bmesh.ops.convex_hull(myBm, input=myBm.verts[:], use_existing_faces=False)
        myDelete = list(myResult.get("geom_interior", [])) + list(myResult.get("geom_unused", []))
        myDelete = [myItem for myItem in myDelete if isinstance(myItem, bmesh.types.BMVert)]
        if myDelete:
            bmesh.ops.delete(myBm, geom=myDelete, context="VERTS")
        myBm.verts.index_update()
        myVerts = [tuple(myVert.co) for myVert in myBm.verts]
        myFaces = [[myVert.index for myVert in myFace.verts] for myFace in myBm.faces]
        myBm.free()
        if not myFaces:
            raise ValueError("Convex hull found no faces; the points may be flat or on a line")
        myNote = "Convex hull wraps the outside of the points. It fills in any dents or holes."

    elif myMethod == "voxel_remesh":
        if len(mySource.data.polygons) == 0:
            raise ValueError("voxel_remesh needs a mesh that already has faces; a bare point cloud has none. Make faces first, or use convex_hull / open3d_poisson.")
        myVoxel = myGetFloat(myCommand, "voxel_size", 0.1, 0.001)
        myBiggest = max(mySource.dimensions) if max(mySource.dimensions) > 0 else 1.0
        if myBiggest / myVoxel > 400:
            raise ValueError("voxel_size is too small for this object (more than 400 voxels across); use a larger value")
        myCopy = myCopyMeshObject(mySource, myName)
        myCopy.data.remesh_voxel_size = myVoxel
        mySelectObject(myCopy)
        bpy.ops.object.voxel_remesh()
        return myMeshResult(myCopy, "Voxel remeshed " + mySource.name + " into " + myCopy.name, {"source": mySource.name, "method": myMethod})

    else:
        myPoints = myPointsFromObject(mySource, 4)
        myDepth = myGetInt(myCommand, "depth", 8, 4, 11)
        myVerts, myFaces = myReconstructOpen3d(myPoints, myMethod, myDepth)
        myNote = "Reconstructed with the external open3d library."

    myObject = myAddMeshObject(myName, myVerts, [], myFaces, {})
    myObject.location = mySource.location
    myObject.rotation_euler = mySource.rotation_euler
    myObject.scale = mySource.scale
    return myMeshResult(myObject, "Reconstructed " + myObject.name + " from " + mySource.name + " using " + myMethod, {"source": mySource.name, "method": myMethod, "note": myNote})


# --------------------------------------------------
# v011 geometry commands: object management
# --------------------------------------------------

def myCmdSetObjectMode(myCommand):
    myObject = myRequireObject(myCommand["object"])
    myMode = myGetChoice(myCommand, "mode", "OBJECT", ("OBJECT", "EDIT"))
    mySelectObject(myObject)
    bpy.ops.object.mode_set(mode=myMode)
    return {"ok": True, "message": myObject.name + " is now in " + myMode + " mode", "object": myObject.name, "mode": myObject.mode}


def myCmdSetVisibility(myCommand):
    myObject = myRequireObject(myCommand["object"])
    myVisible = myGetBool(myCommand, "visible", True)
    myObject.hide_set(not myVisible)
    myObject.hide_render = not myVisible
    return {"ok": True, "message": myObject.name + (" shown" if myVisible else " hidden"), "object": myObject.name, "visible": myObject.visible_get()}


def myCmdApplyTransform(myCommand):
    myObject = myRequireObject(myCommand["object"])
    myLocation = myGetBool(myCommand, "location", True)
    myRotation = myGetBool(myCommand, "rotation", True)
    myScale = myGetBool(myCommand, "scale", True)
    myEnterObjectMode(myObject)
    mySelectObject(myObject)
    try:
        bpy.ops.object.transform_apply(location=myLocation, rotation=myRotation, scale=myScale)
    except RuntimeError as myError:
        raise RuntimeError("Could not apply the transform: " + str(myError).strip())
    myResult = myObjectState(myObject)
    if myObject.type == "MESH":
        myResult.update(myMeshCounts(myObject.data))
    myResult.update({"ok": True, "message": "Applied transform to " + myObject.name})
    return myResult


def myCmdExportMesh(myCommand):
    myObject = myRequireMeshObject(myCommand["object"])
    myPreset = myGetChoice(myCommand, "preset", "temp", ("temp", "project"))
    myFileName = re.sub(r"[^A-Za-z0-9_.-]", "_", str(myCommand.get("filename", myObject.name))).lstrip(".")
    if not myFileName:
        raise ValueError("filename is empty after removing unsafe characters")
    if not myFileName.lower().endswith(".obj"):
        myFileName += ".obj"

    if myPreset == "temp":
        myFolder = os.path.join(tempfile.gettempdir(), "blender_web_export")
    else:
        if not bpy.data.filepath:
            raise RuntimeError("The project preset needs a saved .blend file; save it once in Blender first")
        myFolder = bpy.path.abspath("//exports")
    os.makedirs(myFolder, exist_ok=True)
    myPath = os.path.join(myFolder, myFileName)

    myEnterObjectMode(myObject)
    mySelectObject(myObject)
    if hasattr(bpy.ops.wm, "obj_export"):
        bpy.ops.wm.obj_export(filepath=myPath, export_selected_objects=True)
    elif hasattr(bpy.ops, "export_scene") and hasattr(bpy.ops.export_scene, "obj"):
        bpy.ops.export_scene.obj(filepath=myPath, use_selection=True)
    else:
        raise RuntimeError("This Blender (" + bpy.app.version_string + ") has no OBJ exporter enabled")

    if not os.path.isfile(myPath):
        raise RuntimeError("The export finished but no file was written to " + myPath)
    return {
        "ok": True,
        "message": "Exported " + myObject.name + " to " + myPath,
        "object": myObject.name,
        "filepath": myPath,
        "bytes": os.path.getsize(myPath),
        "blender_version": bpy.app.version_string,
    }


def myCmdListCommands(myCommand):
    myItems = [
        {"name": myName, "required": list(myEntry[1]), "optional": list(myEntry[2])}
        for myName, myEntry in sorted(myGeometryCommands.items())
    ]
    return {"ok": True, "message": str(len(myItems)) + " geometry commands", "count": len(myItems), "commands": myItems, "aliases": myActionAliases}


# --------------------------------------------------
# v011 command registry: name -> (function, required, optional)
# --------------------------------------------------

myGeometryCommands = {
    "create_point_cloud": (myCmdCreatePointCloud, (), ("name", "points", "shape", "count", "seed", "size", "radius", "main_radius", "tube_radius", "expression", "x_min", "x_max", "y_min", "y_max") + myTransformKeys),
    "create_mesh": (myCmdCreateMesh, ("vertices",), ("name", "edges", "faces") + myTransformKeys),
    "create_object": (myCmdCreateObject, (), ("name",) + myTransformKeys),
    "create_torus": (myCmdCreateTorus, (), ("name", "main_radius", "tube_radius", "major_segments", "minor_segments", "irregularity", "seed") + myTransformKeys),
    "create_sphere": (myCmdCreateSphere, (), ("name", "radius", "segments", "rings") + myTransformKeys),
    "create_cylinder": (myCmdCreateCylinder, (), ("name", "radius", "height", "segments", "caps") + myTransformKeys),
    "create_grid": (myCmdCreateGrid, (), ("name", "width", "height", "x_subdivisions", "y_subdivisions", "z_function") + myTransformKeys),
    "get_mesh_stats": (myCmdGetMeshStats, ("object",), ()),
    "get_vertices": (myCmdGetVertices, ("object",), ("start", "count")),
    "clear_mesh": (myCmdClearMesh, ("object",), ()),
    "add_vertices": (myCmdAddVertices, ("object", "vertices"), ("method",)),
    "set_vertex": (myCmdSetVertex, ("object", "index", "position"), ()),
    "move_vertices": (myCmdMoveVertices, ("object", "offset"), ("indices",)),
    "scale_vertices": (myCmdScaleVertices, ("object", "scale"), ("indices", "center")),
    "rotate_vertices": (myCmdRotateVertices, ("object", "rotation"), ("indices", "center")),
    "select_vertices": (myCmdSelectVertices, ("object", "indices"), ("mode",)),
    "connect_vertices": (myCmdConnectVertices, ("object",), ("pairs", "use_selected")),
    "generate_neighbor_edges": (myCmdGenerateNeighborEdges, ("object",), ("neighbors", "max_distance")),
    "create_face": (myCmdCreateFace, ("object",), ("indices", "use_selected")),
    "create_faces": (myCmdCreateFaces, ("object", "faces"), ()),
    "generate_grid_faces": (myCmdGenerateGridFaces, ("object", "columns", "rows"), ("split",)),
    "triangulate_mesh": (myCmdTriangulateMesh, ("object",), ("quad_method", "ngon_method")),
    "recalculate_normals": (myCmdRecalculateNormals, ("object",), ("inside",)),
    "merge_vertices": (myCmdMergeVertices, ("object",), ("distance",)),
    "remove_duplicate_vertices": (myCmdRemoveDuplicateVertices, ("object",), ()),
    "create_face_from_selected": (myCmdCreateFaceFromSelected, ("object",), ("indices",)),
    "reconstruct_surface": (myCmdReconstructSurface, ("object", "method"), ("name", "axis", "grid_columns", "grid_rows", "voxel_size", "depth")),
    "set_object_mode": (myCmdSetObjectMode, ("object", "mode"), ()),
    "set_visibility": (myCmdSetVisibility, ("object", "visible"), ()),
    "apply_transform": (myCmdApplyTransform, ("object",), ("location", "rotation", "scale")),
    "export_mesh": (myCmdExportMesh, ("object",), ("filename", "preset")),
    "list_commands": (myCmdListCommands, (), ()),
}

# Names an agent is likely to guess map onto the older v010 commands
myActionAliases = {
    "delete_object": "delete",
    "rename_object": "rename",
    "duplicate_object": "duplicate",
    "select_object": "select",
    "move_object": "move",
    "rotate_object": "set_rotation",
    "scale_object": "set_scale",
}


def myRunGeometryCommand(myAction, myCommand):
    myHandler, myRequired, myOptional = myGeometryCommands[myAction]

    myAllowed = set(myRequired) | set(myOptional) | {"action", "id"}
    myUnknown = sorted(myKey for myKey in myCommand if myKey not in myAllowed)
    if myUnknown:
        raise ValueError(
            "Unknown parameter(s) for " + myAction + ": " + ", ".join(myUnknown)
            + ". Allowed: " + ", ".join(sorted(myAllowed - {"action", "id"}))
        )

    myMissing = [myKey for myKey in myRequired if myKey not in myCommand]
    if myMissing:
        raise ValueError(myAction + " is missing required parameter(s): " + ", ".join(myMissing))

    myResult = myHandler(myCommand)
    myResult.setdefault("ok", True)
    return myResult



# --------------------------------------------------
# Command execution (Blender main thread only)
# --------------------------------------------------

def myExecuteCommand(myCommand, myReply):
    myAction = myCommand.get("action")
    myObjectName = myCommand.get("object", "Cube")
    myScene = bpy.context.scene

    if myPendingRender is not None and myAction not in myAllowedWhileRendering:
        return {"ok": False, "message": "Blender is rendering; wait for it to finish (Esc in the render window cancels)"}

    myAction = myActionAliases.get(myAction, myAction)

    if myAction in myGeometryCommands:
        return myRunGeometryCommand(myAction, myCommand)

    if myAction == "status":
        return {
            "ok": True,
            "message": "Blender bridge is running",
            "bridge_version": myBridgeVersion,
            "geometry_commands": len(myGeometryCommands),
            "blender_version": bpy.app.version_string,
            "scene": myScene.name,
            "filepath": bpy.data.filepath,
            "frame": myScene.frame_current,
            "frame_start": myScene.frame_start,
            "frame_end": myScene.frame_end,
            "fps": myScene.render.fps,
        }

    if myAction == "move":
        myObject = myRequireObject(myObjectName)
        myObject.location = myParseVec(myCommand.get("location"), "location")
        myResult = myObjectState(myObject)
        myResult.update({"ok": True, "message": myObject.name + " moved"})
        return myResult

    if myAction == "set_rotation":
        myObject = myRequireObject(myObjectName)
        myObject.rotation_euler = myParseVec(myCommand.get("rotation"), "rotation")
        myResult = myObjectState(myObject)
        myResult.update({"ok": True, "message": myObject.name + " rotation set"})
        return myResult

    if myAction == "set_scale":
        myObject = myRequireObject(myObjectName)
        myObject.scale = myParseVec(myCommand.get("scale"), "scale")
        myResult = myObjectState(myObject)
        myResult.update({"ok": True, "message": myObject.name + " scale set"})
        return myResult

    if myAction == "reset":
        myObject = myRequireObject(myObjectName)
        myObject.location = (0, 0, 0)
        myObject.rotation_euler = (0, 0, 0)
        myObject.scale = (1, 1, 1)
        myResult = myObjectState(myObject)
        myResult.update({"ok": True, "message": myObject.name + " reset"})
        return myResult

    if myAction == "create_primitive":
        myPrimitiveType = myCommand.get("primitive", "cube")
        myName = str(myCommand.get("name", "")).strip()
        myObject = myCreatePrimitiveMesh(myPrimitiveType, myName)
        if myObject is None:
            raise RuntimeError("Primitive was not created")
        myApplyTransform(myObject, myCommand)
        myResult = myObjectState(myObject)
        myResult.update({
            "ok": True,
            "message": "Created " + str(myPrimitiveType) + " named " + myObject.name,
            "primitive": myPrimitiveType,
        })
        return myResult

    if myAction == "rename":
        myObject = myRequireObject(myObjectName)
        myNewName = str(myCommand.get("new_name", "")).strip()
        if not myNewName:
            raise ValueError("new_name cannot be empty")
        myOldName = myObject.name
        myObject.name = myNewName
        return {
            "ok": True,
            "message": "Renamed " + myOldName + " to " + myObject.name,
            "old_name": myOldName,
            "object": myObject.name,
        }

    if myAction == "duplicate":
        myObject = myRequireObject(myObjectName)
        myCopy = myObject.copy()
        if myObject.data is not None:
            myCopy.data = myObject.data.copy()
        myCollections = list(myObject.users_collection) or [myScene.collection]
        for myCollection in myCollections:
            myCollection.objects.link(myCopy)
        myNewName = str(myCommand.get("new_name", "")).strip()
        if myNewName:
            myCopy.name = myNewName
        myApplyTransform(myCopy, myCommand)
        myResult = myObjectState(myCopy)
        myResult.update({"ok": True, "message": "Duplicated " + myObject.name + " as " + myCopy.name, "source": myObject.name})
        return myResult

    if myAction == "delete":
        myObject = myRequireObject(myObjectName)
        myDeletedName = myObject.name
        bpy.data.objects.remove(myObject, do_unlink=True)
        return {"ok": True, "message": "Deleted " + myDeletedName, "object": myDeletedName}

    if myAction == "select":
        myObject = myRequireObject(myObjectName)
        mySelectObject(myObject)
        return {"ok": True, "message": "Selected " + myObject.name, "object": myObject.name}

    if myAction == "set_color":
        myObject = myRequireObject(myObjectName)
        myColor = myParseVec(myCommand.get("color"), "color", (3, 4))
        if len(myColor) == 3:
            myColor.append(1.0)
        if myObject.data is None or not hasattr(myObject.data, "materials"):
            raise ValueError(myObject.name + " cannot have a material")
        myMatName = myObject.name + "_color"
        myMaterial = bpy.data.materials.get(myMatName)
        if myMaterial is None:
            myMaterial = bpy.data.materials.new(myMatName)
            myMaterial.use_nodes = True
        myNode = myMaterial.node_tree.nodes.get("Principled BSDF")
        if myNode is not None:
            myNode.inputs["Base Color"].default_value = myColor
        myMaterial.diffuse_color = myColor
        if len(myObject.data.materials) == 0:
            myObject.data.materials.append(myMaterial)
        else:
            myObject.data.materials[0] = myMaterial
        return {"ok": True, "message": "Color set on " + myObject.name, "object": myObject.name, "color": myColor}

    if myAction == "keyframe":
        myObject = myRequireObject(myObjectName)
        myFrame = int(myCommand.get("frame", myScene.frame_current))
        myApplyTransform(myObject, myCommand)
        myPaths = []
        for myKey, myPath in (("location", "location"), ("rotation", "rotation_euler"), ("scale", "scale")):
            if myCommand.get(myKey) is not None:
                myPaths.append(myPath)
        if not myPaths:
            myPaths = ["location", "rotation_euler", "scale"]
        for myPath in myPaths:
            myObject.keyframe_insert(data_path=myPath, frame=myFrame)
        return {
            "ok": True,
            "message": "Keyframe set on " + myObject.name + " at frame " + str(myFrame),
            "object": myObject.name,
            "frame": myFrame,
            "keyed": myPaths,
        }

    if myAction == "set_timeline":
        if myCommand.get("frame_start") is not None:
            myScene.frame_start = int(myCommand["frame_start"])
        if myCommand.get("frame_end") is not None:
            myScene.frame_end = int(myCommand["frame_end"])
        if myCommand.get("fps") is not None:
            myScene.render.fps = int(myCommand["fps"])
        if myCommand.get("frame") is not None:
            myScene.frame_set(int(myCommand["frame"]))
        return {
            "ok": True,
            "message": "Timeline updated",
            "frame": myScene.frame_current,
            "frame_start": myScene.frame_start,
            "frame_end": myScene.frame_end,
            "fps": myScene.render.fps,
        }

    if myAction == "list_objects":
        myNames = [myObj.name for myObj in myScene.objects]
        myActive = bpy.context.view_layer.objects.active
        return {
            "ok": True,
            "message": "Scene objects listed",
            "count": len(myNames),
            "objects": myNames,
            "active": myActive.name if myActive else None,
            "items": [
                {
                    "name": myObj.name,
                    "type": myObj.type,
                    "location": [round(myValue, 4) for myValue in myObj.location],
                }
                for myObj in myScene.objects
            ],
        }

    if myAction == "object_info":
        myObject = myRequireObject(myObjectName)
        myResult = myObjectState(myObject)
        myResult.update({
            "ok": True,
            "message": "Object info retrieved",
            "dimensions": list(myObject.dimensions),
            "parent": myObject.parent.name if myObject.parent else None,
            "visible": myObject.visible_get(),
        })
        if myObject.type == "MESH":
            myResult.update(myMeshCounts(myObject.data))
        return myResult

    if myAction == "save_file":
        if not bpy.data.filepath:
            raise RuntimeError("No .blend file path is open yet; save the .blend file once in Blender first")
        bpy.ops.wm.save_mainfile()
        return {"ok": True, "message": "Saved " + bpy.data.filepath, "filepath": bpy.data.filepath}

    if myAction in ("render", "render_image"):
        myStartRender(myCommand, myReply, False)
        return None

    if myAction == "render_movie":
        myStartRender(myCommand, myReply, True)
        return None

    return {"ok": False, "message": "Unsupported action: " + str(myAction)}


def myProcessQueue():
    try:
        myCommand, myReply = myCommandQueue.get_nowait()
    except queue.Empty:
        return 0.05

    try:
        myResult = myExecuteCommand(myCommand, myReply)
    except Exception as myError:
        myResult = {"ok": False, "message": str(myError)}

    if myResult is not None:
        myReplyResult(myCommand, myReply, myResult)

    return 0.01


# --------------------------------------------------
# HTTP bridge
# --------------------------------------------------

def myMakeHandler():
    class MY_RequestHandler(BaseHTTPRequestHandler):
        def log_message(self, myFormat, *myArgs):
            print("Blender Web Bridge:", myFormat % myArgs)

        def mySendJson(self, myCode, myData):
            myBody = json.dumps(myData).encode("utf-8")
            self.send_response(myCode)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(myBody)))
            self.end_headers()
            self.wfile.write(myBody)

        def do_GET(self):
            if self.path != "/status":
                self.send_error(404)
                return
            self.mySendJson(200, {"ok": True, "message": "Blender bridge is running"})

        def do_POST(self):
            if self.path != "/command":
                self.send_error(404)
                return

            # Requiring JSON blocks simple cross-site form posts from other web pages
            if "application/json" not in self.headers.get("Content-Type", ""):
                self.mySendJson(415, {"ok": False, "message": "Content-Type must be application/json"})
                return

            try:
                myLength = int(self.headers.get("Content-Length", "0"))
                if myLength < 1 or myLength > myMaxRequestBytes:
                    raise ValueError("Invalid request size")

                myCommand = json.loads(self.rfile.read(myLength).decode("utf-8"))
                if not isinstance(myCommand, dict):
                    raise ValueError("Command must be a JSON object")

                myReply = {"event": threading.Event(), "result": None}
                myCommandQueue.put_nowait((myCommand, myReply))

                myWait = 3600 if myCommand.get("action") in myLongActions else 120

                if not myReply["event"].wait(timeout=myWait):
                    myResult = {"ok": False, "message": "Blender did not process the command in time"}
                else:
                    myResult = myReply["result"]

                self.mySendJson(200 if myResult.get("ok") else 400, myResult)

            except queue.Full:
                self.mySendJson(503, {"ok": False, "message": "Blender command queue is full"})
            except Exception as myError:
                self.mySendJson(400, {"ok": False, "message": str(myError)})

    return MY_RequestHandler


def myStartBridge():
    global myHttpServer, myServerThread

    if myHttpServer is not None:
        return

    myHandler = myMakeHandler()
    myHttpServer = ThreadingHTTPServer(("127.0.0.1", 8765), myHandler)
    myHttpServer.daemon_threads = True
    myServerThread = threading.Thread(target=myHttpServer.serve_forever, daemon=True)
    myServerThread.start()

    if not bpy.app.timers.is_registered(myProcessQueue):
        bpy.app.timers.register(myProcessQueue, first_interval=0.05)


def myStopBridge():
    global myHttpServer, myServerThread

    if bpy.app.timers.is_registered(myProcessQueue):
        bpy.app.timers.unregister(myProcessQueue)

    if myHttpServer is not None:
        myHttpServer.shutdown()
        myHttpServer.server_close()
        myHttpServer = None
        myServerThread = None


class MY_OT_StartBridge(bpy.types.Operator):
    bl_idname = "my_web_bridge.start"
    bl_label = "Start Web Bridge"

    def execute(self, context):
        try:
            myStartBridge()
            self.report({"INFO"}, "Web Bridge listening on 127.0.0.1:8765")
            return {"FINISHED"}
        except OSError as myError:
            self.report({"ERROR"}, str(myError))
            return {"CANCELLED"}


class MY_OT_StopBridge(bpy.types.Operator):
    bl_idname = "my_web_bridge.stop"
    bl_label = "Stop Web Bridge"

    def execute(self, context):
        myStopBridge()
        self.report({"INFO"}, "Web Bridge stopped")
        return {"FINISHED"}


class MY_PT_WebBridge(bpy.types.Panel):
    bl_label = "Local Web Bridge"
    bl_idname = "MY_PT_local_web_bridge"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Web Bridge"

    def draw(self, context):
        myLayout = self.layout
        myLayout.operator("my_web_bridge.start")
        myLayout.operator("my_web_bridge.stop")
        myLayout.label(text="Local port: 8765")


myClasses = (
    MY_OT_StartBridge,
    MY_OT_StopBridge,
    MY_PT_WebBridge,
)


def register():
    for myClass in myClasses:
        bpy.utils.register_class(myClass)


def unregister():
    myStopBridge()
    for myClass in reversed(myClasses):
        bpy.utils.unregister_class(myClass)


if __name__ == "__main__":
    register()
