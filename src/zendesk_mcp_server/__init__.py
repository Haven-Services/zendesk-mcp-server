def main():
    import asyncio

    from . import server

    asyncio.run(server.main())


def __getattr__(name):
    # `server` builds the Zendesk client on import; load it only when asked for, so
    # `zendesk-mcp-login` runs before any credentials exist.
    if name == "server":
        from . import server

        return server
    raise AttributeError(name)


__all__ = ["main", "server"]
