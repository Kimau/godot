"""Build the Godot engine through FASTBuild (https://www.fastbuild.org).

SCons stays the configuration authority: it writes `compile_commands.json` and the
generated sources, FBuild compiles every translation unit to the exact object path SCons
would have used, then SCons' own archive and link commands are replayed.

Entry points: `scons ... fastbuild=yes` or `python misc/fastbuild/build.py`.
See `misc/fastbuild/README.md`.
"""
