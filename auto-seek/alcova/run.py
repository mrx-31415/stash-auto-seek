"""What Alcova starts on Windows, where run, a shell script, can't be."""

import os
import runpy

HERE = os.path.dirname(os.path.abspath(__file__))
if os.name == "nt":
    # Alcova clears the environment, and the graphics card's own tools are in here.
    system = os.environ.get("SystemRoot", r"C:\Windows")
    os.environ.setdefault("PATH", os.pathsep.join([os.path.join(system, "System32"), system]))
    # Microsoft's C++ runtime, where setup.py had to bring it: ONNX Runtime needs it.
    own = os.path.join(HERE, "venv", "Scripts")
    if os.path.isfile(os.path.join(own, "msvcp140.dll")):
        os.add_dll_directory(own)
runpy.run_path(os.path.join(HERE, "worker.py"), run_name="__main__")
