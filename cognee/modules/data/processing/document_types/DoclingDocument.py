from __future__ import annotations

from cognee.infrastructure.files.utils.open_data_file import open_data_file
from cognee.modules.chunking.Chunker import Chunker
from cognee.shared.logging_utils import get_logger

from .Document import Document

logger = get_logger("DoclingDocument")

try:
    from docling_core.types.doc import DoclingDocument as DoclingCoreDocument
    from docling_core.types.doc import PictureItem, TextItem
except ImportError:
    HAS_DOCLING = False
    DoclingCoreDocument = None
    TextItem = None
    PictureItem = None
else:
    HAS_DOCLING = True


class DoclingDocument(Document):
    """Document type for Docling-processed documents.

    Handles documents that have been processed by Docling and saved as JSON.
    Extracts text content and picture descriptions/captions for chunking.
    """

    type: str = "docling"

    async def read(self, chunker_cls: Chunker, max_chunk_size: int):
        if not HAS_DOCLING:
            raise ImportError(
                "docling_core is not installed. Please install it with: pip install docling-core"
            )

        async with open_data_file(self.raw_data_location, mode="r", encoding="utf-8") as stream:
            logger.info(f"Reading Docling document: {self.raw_data_location}")

            # Load the DoclingDocument from JSON (stream.read() is sync for LocalFileStorage)
            json_content = stream.read()
            doc = DoclingCoreDocument.model_validate_json(json_content)

            async def get_text():
                # Iterate over all items in reading order
                for item, level in doc.iterate_items(with_groups=False):
                    if isinstance(item, TextItem):
                        if item.text:
                            yield item.text
                    elif isinstance(item, PictureItem):
                        # Extract picture descriptions from annotations
                        for annotation in getattr(item, "annotations", []):
                            if hasattr(annotation, "text") and annotation.text:
                                yield f"[Image: {annotation.text}]"

                        # Extract captions
                        for caption_ref in getattr(item, "captions", []):
                            try:
                                # Captions reference TextItems
                                if hasattr(caption_ref, "get_text"):
                                    caption_text = caption_ref.get_text(doc)
                                    if caption_text:
                                        yield f"[Image Caption: {caption_text}]"
                            except (AttributeError, KeyError, TypeError, ValueError) as error:
                                logger.debug("Could not extract caption: %s", error)

            chunker = chunker_cls(self, get_text=get_text, max_chunk_size=max_chunk_size)

            async for chunk in chunker.read():
                yield chunk
