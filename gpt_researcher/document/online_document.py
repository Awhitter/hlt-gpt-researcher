import asyncio
import logging
import os
import aiohttp
import tempfile
from urllib.parse import urljoin

from gpt_researcher.utils.url_security import validate_url

logger = logging.getLogger(__name__)
MAX_HOPS = 6
from langchain_community.document_loaders import (
    PyMuPDFLoader,
    TextLoader,
    UnstructuredCSVLoader,
    UnstructuredExcelLoader,
    UnstructuredMarkdownLoader,
    UnstructuredPowerPointLoader,
    UnstructuredWordDocumentLoader
)


class OnlineDocumentLoader:

    def __init__(self, urls):
        self.urls = urls

    async def load(self) -> list:
        docs = []
        for url in self.urls:
            pages = await self._download_and_process(url)
            for page in pages:
                if page.page_content:
                    docs.append({
                        "raw_content": page.page_content,
                        "url": page.metadata.get("source")
                    })

        if not docs:
            raise ValueError("🤷 Failed to load any documents!")

        return docs

    async def _download_and_process(self, url: str) -> list:
        try:
            headers = {
                "User-Agent": "Mozilla/5.0"
            }
            # The address comes from the caller and the page can redirect, so
            # each hop is checked before it is fetched.
            async with aiohttp.ClientSession() as session:
                current_url = url
                for _ in range(MAX_HOPS):
                    await asyncio.to_thread(validate_url, current_url)
                    async with session.get(current_url, headers=headers, timeout=6, allow_redirects=False) as response:
                        if response.status in (301, 302, 303, 307, 308) and "Location" in response.headers:
                            current_url = urljoin(current_url, response.headers["Location"])
                            continue
                        if response.status != 200:
                            logger.warning(f"Failed to download {url}: HTTP {response.status}")
                            return []

                        content = await response.read()
                        with tempfile.NamedTemporaryFile(delete=False, suffix=self._get_extension(url)) as tmp_file:
                            tmp_file.write(content)
                            tmp_file_path = tmp_file.name

                        return await self._load_document(tmp_file_path, self._get_extension(url).strip('.'))
                logger.warning(f"Too many redirects downloading {url}")
                return []
        except aiohttp.ClientError as e:
            logger.error(f"Failed to process {url}: {e}")
            return []
        except Exception as e:
            logger.error(f"Unexpected error processing {url}: {e}")
            return []

    async def _load_document(self, file_path: str, file_extension: str) -> list:
        ret_data = []
        try:
            loader_dict = {
                "pdf": PyMuPDFLoader(file_path),
                "txt": TextLoader(file_path),
                "doc": UnstructuredWordDocumentLoader(file_path),
                "docx": UnstructuredWordDocumentLoader(file_path),
                "pptx": UnstructuredPowerPointLoader(file_path),
                "csv": UnstructuredCSVLoader(file_path, mode="elements"),
                "xls": UnstructuredExcelLoader(file_path, mode="elements"),
                "xlsx": UnstructuredExcelLoader(file_path, mode="elements"),
                "md": UnstructuredMarkdownLoader(file_path)
            }

            loader = loader_dict.get(file_extension, None)
            if loader:
                ret_data = loader.load()

        except Exception as e:
            logger.error(f"Failed to load document: {file_path}: {e}")
        finally:
            os.remove(file_path)  # 删除临时文件

        return ret_data

    @staticmethod
    def _get_extension(url: str) -> str:
        return os.path.splitext(url.split("?")[0])[1]
