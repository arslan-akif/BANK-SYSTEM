"""Small helpers that don't belong to a single view."""

import qrcode


def qr_svg(data: str, box: int = 8, border: int = 2) -> str:
    """Return an inline SVG string encoding ``data`` as a QR code.

    We build the SVG directly from the QR module matrix (pure Python), so no
    image libraries (Pillow/lxml) are required and the result embeds cleanly in
    an HTML template.
    """
    qr = qrcode.QRCode(border=border, box_size=box)
    qr.add_data(data)
    qr.make(fit=True)
    matrix = qr.get_matrix()

    n = len(matrix)
    size = n * box
    rects = []
    for r, row in enumerate(matrix):
        for c, cell in enumerate(row):
            if cell:
                rects.append(
                    f'<rect x="{c * box}" y="{r * box}" '
                    f'width="{box}" height="{box}"/>'
                )

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" '
        f'viewBox="0 0 {size} {size}" shape-rendering="crispEdges" role="img" '
        f'aria-label="Two-factor QR code">'
        f'<rect width="{size}" height="{size}" fill="#ffffff"/>'
        f'<g fill="#0f172a">{"".join(rects)}</g>'
        f"</svg>"
    )
