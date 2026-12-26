# Vortex

Two braided streams of particles follow rotating targets with damped springs.
The CPU updates positions and velocities in a NumPy array. OpenGL draws additive
point sprites into a floating-point texture and combines seven levels of bloom.

On Windows with the repository dependencies installed, double-click **Vortex.cmd**.
The launcher uses the repository virtual environment if present, followed by the
base Python packages. It builds the physics module if the local PytoPyx EXE is available.

For a fresh environment, run these commands from this directory with Python 3.12,
OpenGL 3.3 and a C compiler available.

```powershell
python -m pip install -r requirements.txt
python -m pip install -e ../..
python -m pytopyx build flow.py -o . --exact
python run.py
```

Rebuild after editing `flow.py`. Without the compiled module, the demo uses Python
with 3,000 particles. The native default is 100,000. Override either with `--count`.

| Control | Action |
| --- | --- |
| Left / right mouse | Attract / repel |
| Space | Pause or resume |
| R | Recenter the streams |
| B | Switch between Python and the compiled module without changing particle count |
| Esc | Close |

`python run.py --bench` compares seven identical simulation steps on 100,000 particles
and checks the states with NumPy. It excludes rendering. The Python loop can be slow.

`python run.py --video vortex.mp4` renders ten seconds at 1280×720, 30 fps, with
scripted interaction. Recording requires FFmpeg with libx264 and a new output path.
