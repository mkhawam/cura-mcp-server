"""Cura MCP Server plugin: an in-process MCP server that drives the running Cura."""


def getMetaData():
    return {}


def register(app):
    # Imported lazily so the package can be imported (e.g. by tests) without Cura.
    from .extension import CuraMCPExtension
    return {"extension": CuraMCPExtension()}
