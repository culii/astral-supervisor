"""Windows image clipboard and preview decoding."""

import os
import subprocess
import tkinter as tk


def windows_image(path, action):
    script = """
    $ErrorActionPreference = 'Stop'
    Add-Type -AssemblyName System.Drawing, System.Windows.Forms
    $source = [Drawing.Image]::FromFile($env:ASTRAL_REFERENCE_IMAGE)
    try {
        if ($env:ASTRAL_REFERENCE_ACTION -eq 'copy') {
            [Windows.Forms.Clipboard]::SetImage($source)
        } else {
            $stream = [IO.MemoryStream]::new()
            try {
                $source.Save($stream, [Drawing.Imaging.ImageFormat]::Png)
                [Console]::Write([Convert]::ToBase64String($stream.ToArray()))
            } finally { $stream.Dispose() }
        }
    } finally { $source.Dispose() }
    """
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-STA", "-Command", script],
        env={**os.environ, "ASTRAL_REFERENCE_IMAGE": str(path), "ASTRAL_REFERENCE_ACTION": action},
        capture_output=True, check=True, timeout=8, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return result.stdout.strip()


def copy_image(path):
    try:
        windows_image(path, "copy")
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def preview_image(parent, path, max_width, max_height):
    try:
        image = tk.PhotoImage(master=parent, file=path)
    except tk.TclError:
        image = tk.PhotoImage(master=parent, data=windows_image(path, "preview"), format="png")
    scale = max(1, (image.width() + max_width - 1) // max_width, (image.height() + max_height - 1) // max_height)
    return image.subsample(scale) if scale > 1 else image
