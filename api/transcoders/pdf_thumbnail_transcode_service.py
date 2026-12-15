import tempfile
from pathlib import Path

import pypdfium2 as pdfium
from app import app
from elody_types import MediafileEntity

from .transcoder import Transcoder


class PDFThumbnailTranscoder(Transcoder, format_name="pdfthumbnail"):
    def transcode(
        self,
        mediafile: MediafileEntity,
        operation_name: str,
        headers: dict | None = None,
        parent_job_id: str | None = None,
        user_email: str | None = None,
        ignore_duplicate_check: bool = False,
    ):

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_dir_path = Path(temp_dir)
            original_filename_as_path = Path(mediafile["original_filename"])
            download_location = temp_dir_path / mediafile["filename"]
            write_location = (
                temp_dir_path
                / f"{original_filename_as_path.parent / original_filename_as_path.stem}.{operation_name}"
            )
            app.logger.info("Starting download of file")
            self.storage.get_file(
                self._get_mediafile_download_link(
                    mediafile,
                    headers,
                    user_email=user_email,
                ),
                download_location,
                headers,
            )
            app.logger.info("Finished download of file")

            try:
                self.transcode_to_pdf_thumbnail(
                    mediafile,
                    download_location,
                    write_location,
                    headers,
                )

                app.logger.info("Finished download of file")
            except Exception as e:
                app.logger.exception(e, stack_info=True)
                raise
            self.storage.upload_thumbnail(
                mediafile,
                write_location.name,
                write_location,
                headers,
                parent_job_id,
                ignore_duplicate_check=ignore_duplicate_check,
            )

    def transcode_to_pdf_thumbnail(
        self,
        mediafile,
        read_location: Path,
        write_location: Path,
        headers=None,
    ):
        """
        Generates a JPEG thumbnail from the first page of a PDF using pypdfium2.
        read_location: str (file path) or bytes / file-like object
        """
        # Open document (accepts file path, bytes, or file object)
        max_size = (300, 300)
        quality = 85
        doc = pdfium.PdfDocument(read_location)

        try:
            page = doc[0]

            width, height = page.get_size()  # in PDF points (1/72 inch)
            scale = min(max_size[0] / width, max_size[1] / height)

            bitmap = page.render(scale=scale)
            pil_img = bitmap.to_pil()

            if pil_img.mode != "RGB":
                pil_img = pil_img.convert("RGB")

            pil_img.save(write_location, format="JPEG", quality=quality)
        finally:
            doc.close()
