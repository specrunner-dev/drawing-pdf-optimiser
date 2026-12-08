"""Drawing PDF Optimiser: shrink architectural drawing-set PDFs on your PC."""

from ._version import __version__
from .pipeline import OptimiseResult, optimise

__all__ = ["optimise", "OptimiseResult", "__version__"]