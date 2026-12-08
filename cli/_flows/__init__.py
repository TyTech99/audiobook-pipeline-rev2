"""Implementation modules behind the thin ``cli.flows`` compatibility facade.

Split by flow so the root-required paths (install, update, uninstall) are
reviewable on their own. Callers outside the CLI keep importing from
``cli.flows``; nothing here is a public import surface.
"""
