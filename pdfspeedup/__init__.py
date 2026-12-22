"""PDF rendering accelerator package."""

from .core import inspect_pdf, optimize_pdf, verify, OptimizeResult, VerifyResult

__all__ = ["inspect_pdf", "optimize_pdf", "verify", "OptimizeResult", "VerifyResult"]
