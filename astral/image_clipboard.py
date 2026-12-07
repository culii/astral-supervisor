"""Windows image clipboard and preview decoding."""

import os
from pathlib import Path
import subprocess
import tkinter as tk
from tkinter import ttk


def windows_image(path, action, max_width=900, max_height=700):
    script = """
    $ErrorActionPreference = 'Stop'
    Add-Type -AssemblyName System.Drawing, System.Windows.Forms
    $source = [Drawing.Image]::FromFile($env:ASTRAL_REFERENCE_IMAGE)
    try {
        if ($env:ASTRAL_REFERENCE_ACTION -eq 'copy') {
            [Windows.Forms.Clipboard]::SetImage($source)
        } else {
            $stream = [IO.MemoryStream]::new()
            $scale = [Math]::Min(1.0, [Math]::Min(
                [double]$env:ASTRAL_PREVIEW_WIDTH / $source.Width,
                [double]$env:ASTRAL_PREVIEW_HEIGHT / $source.Height))
            $width = [Math]::Max(1, [int][Math]::Round($source.Width * $scale))
            $height = [Math]::Max(1, [int][Math]::Round($source.Height * $scale))
            $bitmap = [Drawing.Bitmap]::new($width, $height, [Drawing.Imaging.PixelFormat]::Format32bppArgb)
            $graphics = [Drawing.Graphics]::FromImage($bitmap)
            try {
                $graphics.Clear([Drawing.Color]::FromArgb(255, 16, 25, 42))
                $graphics.CompositingQuality = [Drawing.Drawing2D.CompositingQuality]::HighQuality
                $graphics.InterpolationMode = [Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
                $graphics.PixelOffsetMode = [Drawing.Drawing2D.PixelOffsetMode]::HighQuality
                $graphics.DrawImage($source, 0, 0, $width, $height)
                $bitmap.Save($stream, [Drawing.Imaging.ImageFormat]::Png)
                [Console]::Write([Convert]::ToBase64String($stream.ToArray()))
            } finally {
                $graphics.Dispose()
                $bitmap.Dispose()
                $stream.Dispose()
            }
        }
    } finally { $source.Dispose() }
    """
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-STA", "-Command", script],
        env={**os.environ, "ASTRAL_REFERENCE_IMAGE": str(Path(path).resolve()), "ASTRAL_REFERENCE_ACTION": action,
             "ASTRAL_PREVIEW_WIDTH": str(max_width), "ASTRAL_PREVIEW_HEIGHT": str(max_height)},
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
    if os.name == "nt":
        return tk.PhotoImage(master=parent, data=windows_image(path, "preview", max_width, max_height), format="png")
    image = tk.PhotoImage(master=parent, file=path)
    scale = max(1, (image.width() + max_width - 1) // max_width, (image.height() + max_height - 1) // max_height)
    return image.subsample(scale) if scale > 1 else image


def open_image_preview(parent, path):
    path = Path(path).resolve()
    image = preview_image(parent, path, min(1000, parent.winfo_screenwidth() - 80),
                          min(760, parent.winfo_screenheight() - 120))
    window = tk.Toplevel(parent)
    window.title(path.name)
    window.transient(parent.winfo_toplevel())
    label = ttk.Label(window, image=image)
    label.image = image
    label.pack()
    ttk.Label(window, text=str(path), wraplength=max(300, image.width())).pack(fill="x", padx=8, pady=6)
    window.image_path = path
    window.bind("<Escape>", lambda _: window.destroy())
    return window
