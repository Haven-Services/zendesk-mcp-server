import importlib


def main():
    import asyncio

    server = importlib.import_module(f"{__name__}.server")

    asyncio.run(server.main())


def __getattr__(name):
    # `server` builds the Zendesk client on import; load it only when asked for, so
    # `zendesk-mcp-login` runs before any credentials exist.
    # importlib (not `from . import server`) avoids infinite recursion: the
    # from-import calls hasattr(package, "server"), which re-enters this hook.
    if name == "server":
        return importlib.import_module(f"{__name__}.server")
    raise AttributeError(name)


__all__ = ["main", "server"]
