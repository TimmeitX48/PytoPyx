# Lunar Silk

Interactive CPU cloth dynamics with a ModernGL renderer. Double-click **Cloth.cmd**
on Windows or run the commands below from the repository root. OpenGL 3.3 is
required for the window. Building the native module requires a C compiler.

~~~powershell
python -m pip install -r demo/cloth/requirements.txt
python -m pip install -e .
python -m pytopyx build demo/cloth/fabric.py -o demo/cloth
python demo/cloth/run.py
~~~

The launcher uses the repository virtual environment if present, followed by
the base Python packages. It builds fabric.pyd with dist/pytopyx/pytopyx.exe
if the extension is missing. Rebuild it after editing fabric.py.

| Control | Action |
| --- | --- |
| Left drag | Pull a point and release it |
| Right drag | Cut threads along the stroke |
| Shift + left drag or middle drag | Move the sphere |
| Mouse wheel | Adjust sphere depth |
| W | Toggle wind |
| D | Drop the fabric from all nine pins |
| B | Switch Python / PyToPyx without changing the mesh |
| Space | Pause or resume |
| H | Show or hide the overlay |
| R | Restore the fabric, pins and sphere |
| Esc | Exit |

## How it works

The 81 × 53 grid uses Verlet integration with a fixed 10 ms step. Six passes
of distance constraints link the points along the warp, weft and diagonals.
Each pass also projects points outside the sphere and above the floor. A cut
disables constraints and removes the corresponding triangles. The fabric
can fold through itself; there is no cloth self-collision. The wind is a
procedural force field. OpenGL shades the mesh and draws its projected shadow.

The native module accelerates the same Python functions used by the reference
backend. Without it the interactive demo uses a smaller 25 × 17 mesh.
Switching to Python with B on a full mesh will slow the simulation considerably.

~~~powershell
python demo/cloth/run.py --bench
python demo/cloth/run.py --video lunar-silk.mp4
~~~

The benchmark compares the median of five full-size physics steps with a sphere
and a cut, checking final point states and triangle indices. Rendering and cutting
time are excluded. Recording requires FFmpeg with libx264 and an unused output path.
