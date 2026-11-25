import asyncio, edge_tts, os, sys

W = str(Path(__file__).resolve().parents[1] / 'growth_workspace')
SCRIPT = (
    "Can you see the black dot in the middle of this grid? "
    "I bet you can't. "
    "Right now, without moving your eyes, one square is going dark. "
    "Your brain is painting it in, because it refuses to accept that anything can be truly black on a gray grid. "
    "This is the Hermann grid. "
    "Your visual system thinks every tiny square should be surrounded by light, so it fills in the gap with gray. "
    "Look straight at one dark blob and it dissolves. Shift your gaze and it snaps back. "
    "Your brain is not seeing. It's guessing. "
    "And right now, it guessed wrong again."
)
with open(W + "/hermann_grid_script.txt", "w") as f:
    f.write(SCRIPT)
OUT = W + "/hermann_grid_narration.mp3"


async def main():
    c = edge_tts.Communicate(SCRIPT, "en-US-AndrewNeural", rate="+12%", pitch="-2Hz", volume="+6%")
    await c.save(OUT)


asyncio.run(main())
print("saved", OUT, os.path.getsize(OUT))