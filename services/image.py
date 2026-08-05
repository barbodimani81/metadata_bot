import exiftool

def clean_image_metadata(input_path: str, output_path: str):
    """
    Strips all metadata (including C2PA/JUMBF blocks) and injects realistic 
    smartphone camera EXIF tags using exiftool.
    """
    exif_tags = [
        "-all=",  # Strip all metadata blocks (C2PA, IPTC, Exif, etc.)
        "-Make=Apple",
        "-Model=iPhone 15 Pro",
        "-Software=17.5.1",
        "-LensModel=iPhone 15 Pro back triple camera 6.86mm f/1.78",
        "-FocalLength=6.86 mm",
        "-FNumber=1.78",
        "-ISO=50",
        "-ExposureTime=1/120",
        "-DateTimeOriginal=2026:08:04 14:22:10",
        "-CreateDate=2026:08:04 14:22:10",
        f"-o={output_path}",
        input_path
    ]

    with exiftool.ExifToolHelper() as et:
        et.execute(*exif_tags)