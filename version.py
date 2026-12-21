"""Single source of the Kite Agent version.

Imported by web.py (app version, /api/health), mcp_client.py (MCP clientInfo / User-Agent)
and anything else that reports a version. Keep this module dependency-free so it can be
imported from anywhere without circular imports.
"""
VERSION = "2.10.0"
