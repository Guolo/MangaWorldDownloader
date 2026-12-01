"""Asynchronous utility functions for crawling manga chapters and extracting metadata.

This module provides high-level helpers to:
- Retrieve chapter URLs and the corresponding number of pages.
- Normalize chapter URLs depending on manga type (e.g., Manga, Manhwa).
- Extract the manga type from the series page.
- Fetch download links for individual chapter pages.
- Collect cleaned download links for multiple chapters.

Intended to be used in combination with download utilities to provide a complete
pipeline for scraping and downloading manga content.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re

import aiohttp
from aiohttp import ClientSession
from bs4 import BeautifulSoup

from .config import (
    FIRST_PAGE_SUFFIX_REGEX,
    MANGA_LIKE,
    MAX_RETRIES,
    TIMEOUT,
    WAIT_TIME_RETRIES,
)
from .general_utils import check_real_page


async def fetch_chapter_data(chapter_url: str, session: ClientSession) -> tuple:
    """Fetch the number of pages for a given chapter URL, retrying if necessary."""
    for attempt in range(MAX_RETRIES):
        try:
            async with session.get(chapter_url, timeout=TIMEOUT) as response:
                soup = BeautifulSoup(await response.text(), "html.parser")
                validated_soup = await check_real_page(soup, session, TIMEOUT)
                # All pages are rendered in a single HTML document:
                # <img class="reader-page" data-reader-image src=".../N.jpg">
                page_items = validated_soup.select("img.reader-page[src]")
                if page_items:
                    return chapter_url, str(len(page_items))  # Page count found

        except (aiohttp.ClientError, asyncio.TimeoutError):
            pass

        if attempt < MAX_RETRIES - 1:
            delay = random.uniform(1, WAIT_TIME_RETRIES - 1)  # noqa: S311
            await asyncio.sleep(delay)

    message = f"Failed to fetch chapter data for {chapter_url}."
    logging.error(message)
    return None, None


async def get_chapter_urls_and_pages(
    soup: BeautifulSoup,
    session: ClientSession,
) -> tuple:
    """Extract chapter URLs and the corresponding number of pages."""
    # Chapter links on the series page: <a class="ch" href=".../read/<id>">
    chapter_items = soup.select("a.ch[href*='/read/']")
    tasks = []

    for chapter_item in chapter_items:
        chapter_url = chapter_item["href"]
        tasks.append(fetch_chapter_data(chapter_url, session))

    results = await asyncio.gather(*tasks)

    # Filter out None results (failed requests) and unpack results
    chapter_urls = []
    pages_per_chapter = []

    for result in results:
        if result[0]:
            chapter_urls.append(result[0])
            pages_per_chapter.append(result[1])

    # The page lists chapters from newest to oldest: reverse them
    return chapter_urls[::-1], pages_per_chapter[::-1]


async def extract_chapters_info(soup: BeautifulSoup) -> tuple:
    """Extract chapter URLs and page numbers."""
    async with aiohttp.ClientSession() as session:
        chapter_urls, pages_per_chapter = await get_chapter_urls_and_pages(
            soup,
            session,
        )
        return chapter_urls, pages_per_chapter


def generate_chapter_url(chapter_url: str, manga_type: str) -> str | None:
    """Return the normalized chapter URL based on manga type, or None if unsupported."""
    if manga_type in MANGA_LIKE:
        return f"{chapter_url}/1"

    # Manhwa are paginated differently by default. The URL below adjusts it to behave
    # like a Manga, displaying one image per page.
    if manga_type == "Manhwa":
        return chapter_url.replace("?style=list", "/1?style=pages")

    log_message = f"Manga type '{manga_type}' is not supported."
    logging.warning(log_message)
    return None


async def fetch_download_link(
    chapter_url: str,
    session: ClientSession,
    manga_type: str | None = None,
) -> str | None:
    """Fetch the download link for the first image in a chapter page."""
    if manga_type is None:
        logging.warning("Manga type not found.")
        return None

    url_to_fetch = generate_chapter_url(chapter_url, manga_type)

    for attempt in range(MAX_RETRIES):
        try:
            async with session.get(url_to_fetch, timeout=TIMEOUT) as response:
                soup = BeautifulSoup(await response.text(), "html.parser")
                validated_soup = await check_real_page(soup, session, TIMEOUT)
                img_items = validated_soup.select("img.reader-page[src]")

                # Download link found: take the FIRST page (".../1.jpg"), since
                # the suffix regex in extract_download_links expects "1.<ext>".
                if img_items:
                    return img_items[0]["src"]

        except (aiohttp.ClientError, asyncio.TimeoutError):
            pass

        # Delay before retrying, but not after the last attempt
        if attempt < MAX_RETRIES - 1:
            delay = 1 + random.uniform(0, WAIT_TIME_RETRIES)  # noqa: S311
            await asyncio.sleep(delay)

    message = f"Failed to fetch download link for {chapter_url}."
    logging.error(message)
    return None


async def extract_download_links(
    chapter_urls: list[str],
    start_index: int,
    end_index: int,
    manga_type: str,
) -> list[str]:
    """Extract the download links for a list of chapter URLs."""
    async with aiohttp.ClientSession() as session:
        tasks = [
            fetch_download_link(chapter_url, session, manga_type=manga_type)
            for chapter_url in chapter_urls
        ]

        # Wait for all tasks to complete and filter out None values
        download_links = await asyncio.gather(*tasks)

        # Remove the suffix from each download link
        return [
            re.sub(FIRST_PAGE_SUFFIX_REGEX, "", download_link)
            for download_link in download_links[start_index:end_index]
            if download_link
        ]


def extract_manga_type(soup: BeautifulSoup, manga_slug: str) -> str | None:
    """Extract the type of manga (e.g., "Manga") from the 'Tipo:' field of the page."""
    for dt in soup.find_all("dt"):
        if dt.get_text(strip=True).rstrip(":").lower() == "tipo":
            dd = dt.find_next_sibling("dd")
            if dd:
                return dd.get_text(strip=True)

    return None


def extract_volume_number(name: str) -> int:
    """Extract volume number by title."""
    match = re.search(r"\d+", name)
    return int(match.group()) if match else 0


def extract_chapter_number(title: str) -> float:
    """Extract the chapter number from a title like 'Monster Capitolo 162 Scan ITA'."""
    match = re.search(r"(?:capitolo|chapter)\s*(\d+(?:\.\d+)?)", title, re.IGNORECASE)
    return float(match.group(1)) if match else 0.0


def extract_volume_info(soup: BeautifulSoup) -> list[dict]:
    """Extract the volume list and relative list of chapter URLs.

    If a page doesn't contain volumes, it returns an empty list.
    Output:
        [
            {"name": "Volume 1", "chapters": [{"title": ..., "url": ...}, ...]},
            ...
        ]
    """
    volume_elements = soup.select("div.volume")

    if not volume_elements:
        # No available volumes
        logging.error("The selected link doesn't have available volumes.")
        return []

    volumes = []
    for vol in volume_elements:
        # Volume name
        name_tag = vol.select_one(".volume-name")
        volume_name = name_tag.get_text(strip=True) if name_tag else "Volume"

        # Volume chapters
        chapters = [
            {"title": a["title"], "url": a["href"]}
            for a in vol.select("ul.volume-chapters a.ch[href*='/read/']")
        ]

        if chapters:
            chapters.sort(key=lambda chap: extract_chapter_number(chap["title"]))
            volumes.append({"name": volume_name, "chapters": chapters})

    # Return sorted volumes by number
    volumes.sort(key=lambda v: extract_volume_number(v["name"]))
    return volumes
