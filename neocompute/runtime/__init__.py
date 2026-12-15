"""Code that runs inside compute environments. Depends only on cloudpickle (and fsspec where used)."""

try:  # ``modal://<volume>/<path>`` URLs (see modalfs), loaded only when used
    from fsspec.registry import register_implementation as _register

    _register("modal", "neocompute.runtime.modalfs.ModalVolumeFileSystem", clobber=True)
except ImportError:  # fsspec is not installed in this job
    pass
