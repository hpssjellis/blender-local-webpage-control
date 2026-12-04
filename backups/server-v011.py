import asyncio
import json
import webbrowser
from pathlib import Path

from aiohttp import web, ClientSession, ClientTimeout

# --------------------------------------------------
# Configuration
# --------------------------------------------------

myFolder = Path(__file__).resolve().parent
myBlenderUrl = "http://127.0.0.1:8765"
myWebUrl = "http://127.0.0.1:3000"

# Only pages served by this server may open the WebSocket
myAllowedOrigins = ["http://127.0.0.1:3000", "http://localhost:3000"]

# Renders can take a long time, so commands wait up to one hour
myCommandTimeout = ClientTimeout(total=3600)

# Point clouds and meshes sent as JSON can be large (8 MB matches the Blender addon limit)
myMaxMessageBytes = 8 * 1024 * 1024
myStatusTimeout = ClientTimeout(total=5)

myRoutes = web.RouteTableDef()

# --------------------------------------------------
# Serve webpage
# --------------------------------------------------

@myRoutes.get("/")
async def myIndex(myRequest):
    myFile = myFolder / "index.html"

    if not myFile.exists():
        return web.Response(
            text="ERROR: index.html was not found beside server.py",
            status=404
        )

    print("Webpage requested: index.html")
    return web.FileResponse(myFile, headers={"Cache-Control": "no-store"})


# --------------------------------------------------
# WebSocket connection from webpage
# --------------------------------------------------

@myRoutes.get("/ws")
async def myWebSocket(myRequest):

    myOrigin = myRequest.headers.get("Origin")

    if myOrigin and myOrigin not in myAllowedOrigins:
        print("Blocked WebSocket from origin:", myOrigin)
        return web.Response(text="Origin not allowed", status=403)

    print("Browser WebSocket connection requested")

    mySocket = web.WebSocketResponse(heartbeat=30, max_msg_size=myMaxMessageBytes)
    await mySocket.prepare(myRequest)

    print("Browser connected to Python server")

    async with ClientSession(timeout=myCommandTimeout) as mySession:

        # Check Blender connection immediately
        try:
            async with mySession.get(
                myBlenderUrl + "/status",
                timeout=myStatusTimeout
            ) as myResponse:

                myStatus = await myResponse.json()
                myStatus["action"] = "status"

                print("Blender status:", myStatus)

                await mySocket.send_json(myStatus)

        except Exception as myError:

            print("BLENDER CONNECTION ERROR:", myError)

            await mySocket.send_json({
                "ok": False,
                "action": "status",
                "message": "Python server is running, but Blender is not responding."
            })

        # Receive commands from webpage
        async for myMessage in mySocket:

            if myMessage.type == web.WSMsgType.TEXT:

                myAction = None

                try:

                    myCommand = json.loads(myMessage.data)

                    myText = json.dumps(myCommand)
                    print("Command from webpage:", myText if len(myText) < 300 else myText[:300] + "... (" + str(len(myText)) + " characters)")

                    if not isinstance(myCommand, dict):
                        raise ValueError("Command must be a JSON object")

                    myAction = myCommand.get("action")

                    if not isinstance(myAction, str) or not myAction.strip():
                        raise ValueError("Command needs an \"action\" string, for example {\"action\": \"list_commands\"}")

                    async with mySession.post(
                        myBlenderUrl + "/command",
                        json=myCommand
                    ) as myResponse:

                        myResult = await myResponse.json()

                        myReplyText = json.dumps(myResult)
                        print("Blender response:", myReplyText if len(myReplyText) < 300 else myReplyText[:300] + "...")

                        await mySocket.send_json(myResult)

                except Exception as myError:

                    print("COMMAND ERROR:", myError)

                    await mySocket.send_json({
                        "ok": False,
                        "action": myAction,
                        "message": str(myError)
                    })

            elif myMessage.type == web.WSMsgType.ERROR:

                print("WebSocket error:", mySocket.exception())

    print("Browser disconnected")

    return mySocket


# --------------------------------------------------
# Server startup
# --------------------------------------------------

async def myOnStartup(myApp):

    print("")
    print("======================================")
    print(" BLENDER WEB BRIDGE v011")
    print("======================================")
    print("Python server started")
    print("Webpage:", myWebUrl)
    print("WebSocket:", myWebUrl + "/ws")
    print("Blender:", myBlenderUrl)
    print("======================================")

    try:
        async with ClientSession(timeout=myStatusTimeout) as mySession:

            async with mySession.get(myBlenderUrl + "/status") as myResponse:

                myStatus = await myResponse.json()

                print("Blender connection:", myStatus)

    except Exception as myError:

        print("WARNING: Blender is not responding:", myError)

    asyncio.get_running_loop().call_later(
        1.0,
        lambda: webbrowser.open(myWebUrl)
    )


# --------------------------------------------------
# Build application
# --------------------------------------------------

myApp = web.Application()
myApp.add_routes(myRoutes)
myApp.on_startup.append(myOnStartup)


# --------------------------------------------------
# Run server
# --------------------------------------------------

if __name__ == "__main__":

    print("Starting Blender Web Bridge...")

    web.run_app(
        myApp,
        host="127.0.0.1",
        port=3000
    )
