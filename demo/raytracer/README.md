# Afterglow

Interactive CPU ray tracing in Python. PyToPyx compiles the same pixel loop that
runs in the reference interpreter. Pygame handles input, scaling and display.

On Windows, double-click **Raytracer.cmd**. The launcher uses the repository
virtual environment if present and builds the native module with the local
PyToPyx executable if available. A C compiler is needed to build it.

## Run from the repository root

~~~powershell
python -m pip install -r demo/raytracer/requirements.txt
python -m pip install -e .
python -m pytopyx build demo/raytracer/rays.py -o demo/raytracer
python demo/raytracer/run.py
~~~

Rebuild after editing rays.py. Without the extension the demo runs on CPython.
The reference backend draws in short strips so you can still switch back with B.

| Control | Action |
| --- | --- |
| Drag with the left button | Orbit and raise or lower the camera |
| Wheel | Dolly in or out |
| Space | Freeze the camera drift and light, then accumulate 48 samples per pixel for smoother edges and soft shadows |
| B | Switch Python / PyToPyx at the same resolution |
| + / − | Change internal width from 256 to 768 pixels |
| R | Reset the view and light |
| H | Toggle the overlay |
| Esc | Exit |

## Compare and export

~~~powershell
python demo/raytracer/run.py --bench
python demo/raytracer/run.py --render afterglow.png --width 1280 --samples 24
~~~

The benchmark times only tracing, taking the median of five matching camera
and light configurations at 160×90. It compares the linear RGB buffers with
relative and absolute tolerances of 1e-10. The interactive overlay reports
CPU tracing time per sample, excluding presentation and post-processing.

The scene uses analytic sphere and plane intersections, up to six surface
hits per ray, a moving area light and a procedural sky. Glass uses Snell's
law at both interfaces with absorption along the chord. Reflected studio lights
and contact shadows are approximations. This is a ray tracer, not a full
light transport simulation.
