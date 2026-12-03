"""Static-analysis fixture. The example is never evaluated at runtime."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import subprocess

    def preview(untrusted_text: str) -> None:
        subprocess.run(untrusted_text, shell=True)
