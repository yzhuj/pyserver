"""Start the PyServer dashboard from this checkout."""
import os
from pathlib import Path
import sys


if __name__ == "__main__":
    script = Path(__file__).resolve()
    executable = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    for env in (script.parent / ".venv", Path.home() / ".venvs" / "pyserver"):
        python = env / executable
        if python.is_file():
            if Path(sys.prefix).resolve() != env.resolve():
                os.execv(str(python), [str(python), str(script), *sys.argv[1:]])
            break

    from PyServer.manager import main

    main()
