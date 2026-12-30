"""Install the Python dependencies selected by the server's tool flags."""

import subprocess
import sys
from importlib.util import find_spec
from pathlib import Path


def main() -> None:
    root = Path(__file__).resolve().parent
    if find_spec("pip") is None:
        subprocess.run([sys.executable, "-m", "ensurepip"], cwd=root, check=True)
    pip = [sys.executable, "-m", "pip", "install"]

    # Bootstrap the .env reader before loading the server configuration.
    if find_spec("dotenv") is None:
        subprocess.run([*pip, "python-dotenv>=1.2.4"], cwd=root, check=True)

    from config import tool_enabled

    word = tool_enabled("ENABLE_WORD_TOOLS")
    pptx = tool_enabled("ENABLE_PPTX_TOOLS")
    latex = tool_enabled("ENABLE_LATEX_TOOLS")
    typst = tool_enabled("ENABLE_TYPST_TOOLS")
    skills = tool_enabled("ENABLE_SKILLS_TOOLS")
    local_ai = tool_enabled("ENABLE_LOCAL_AI_TOOLS")
    tool_enabled("ENABLE_MENDELEY_TOOLS")
    requirements = ["requirements-word.txt" if word else "requirements-base.txt"]
    if pptx:
        requirements.append("requirements-pptx.txt")
    if local_ai:
        if word and not pptx:
            requirements = ["requirements.txt"]
        else:
            requirements.append("requirements-ai.txt")

    print(
        f"Word={word}, PPTX={pptx}, LaTeX={latex}, Typst={typst}, Skills={skills}, Local AI={local_ai}. "
        f"Installing {', '.join(requirements)}",
        flush=True,
    )
    for filename in requirements:
        pip.extend(["-r", filename])
    subprocess.run(pip, cwd=root, check=True)


if __name__ == "__main__":
    main()
