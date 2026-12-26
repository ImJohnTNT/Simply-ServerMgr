# MC Server Manager

Local desktop manager for Minecraft servers already on this PC.

## Start

Double-click `Launch.bat`, or run:

```bat
python app.py
```

The app opens in a desktop window. It only listens on `127.0.0.1`.

## What it can do

- Import a server folder or zip from this machine
- Keep using the original folder, or copy it into the manager library
- Start, stop, restart, and force stop
- Live server console with command input
- Browse, view, and edit server files
- Auto-detect Paper/Spigot jars, Fabric, Quilt, Forge, and NeoForge
- Use a bundled `jre` when the server pack includes one

Imported servers are remembered in `%LOCALAPPDATA%\MCServerManager`.
