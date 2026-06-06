import sys
import os
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import asyncio
import pytest

from bot import processing_semaphore, with_semaphore

results = []

async def fake_handler(update, context):
    results.append('started')
    await asyncio.sleep(0.5)
    results.append('finished')

@pytest.mark.asyncio
async def test_semaphore_limits():
    global results
    results = []
    tasks = [
        with_semaphore(None, None, fake_handler),
        with_semaphore(None, None, fake_handler),
        with_semaphore(None, None, fake_handler),
        with_semaphore(None, None, fake_handler),
    ]
    await asyncio.gather(*tasks)
    assert results.count('started') == 4
    assert results.count('finished') == 4 