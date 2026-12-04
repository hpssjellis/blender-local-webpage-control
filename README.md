
Presently using version v011 as of Dec 4th, 2026


# blender-local-webpage-control
Using a blender addon- a python websocket server and a webpage to control blender.



Note the goal is to eventually get this on a very capable web LLM like what I have running at  

https://webmcu-ai.github.io/local-agentic-web/index.html


For now this is just testing controlling blender from a webpage using a python web socket server and with a blender-addon installed and started in blender.

# Step1

1. Download the entire repository
2. One the DOS or powershell console in the repository folder ```cd [the folder]```
3.  once run ```pip install aiohttp```
4.  to run do ```python server.py```   The webpage should auto load.


Note: In Blender edit preferences the addon will be called "Local Blender Web Bridge"


Send your request to an LLM while attaching the [prompt.txt](prompt.txt)

How to ask
With the teaching file attached, type a normal request, for example:

```Build a small table: a flat round top with radius 1.2 and thickness 0.1, standing on four thin legs 0.8 tall, and make it brown.```

Other good first tests:


```A donut with a bumpy surface, colored pink.```

```Make a staircase with 6 steps.```

```A bowl-shaped surface made from a formula.```

