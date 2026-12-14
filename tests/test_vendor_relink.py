"""MEL vendor names written short ("Polarmarine" for "Polarmarine Scandinavia AB") link to the one vendor they
start; short or shared forms link to nothing."""

import uuid

from app.core.container import Container
from app.db.session import open_session
from app.domain.principal import TenantContext
from app.modules.equipment.mel import _Matcher
from app.modules.imports.importer import Taxonomy
from tests.test_imports import _existing_vendor


async def test_short_vendor_names_link_to_the_one_vendor_they_start(container: Container) -> None:
    tag = uuid.uuid4().hex[:6]
    word = f"zephyrmarine{tag}"
    polar = await _existing_vendor(container, f"{word.title()} Scandinavia AB", f"{word}-maitest.com")
    await _existing_vendor(container, f"Kestrel{tag} Pumps Ltd", f"kestrel-{tag}-a-maitest.com")
    await _existing_vendor(container, f"Kestrel{tag} Valves Ltd", f"kestrel-{tag}-b-maitest.com")
    async with open_session(container.sessionmaker, TenantContext.platform()) as s:
        m = _Matcher(s, await Taxonomy.load(s))
        assert await m._by_first_words(word) == polar  # the MEL's "Zephyrmarine..." is that vendor
        assert (
            await m._by_first_words(f"kestrel{tag}") is None
        )  # two vendors start that way: a person decides
        assert await m._by_first_words("ric") is None  # too short to stand for anything
        assert await m._by_first_words(f"{word} scandinavia extra") is None  # longer than the name: no match
