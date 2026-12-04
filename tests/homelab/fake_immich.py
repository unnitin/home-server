"""An in-memory Immich for the curation tests (test_photo_review.py,
test_curation_rules.py): albums, photos, named people, the two searches and
the three album writes, patched over homelab.adapters.immich_api. Nothing here
can delete a photo, as in the adapter.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from homelab.adapters import immich_api


@dataclass
class Photo:
    id: str
    taken: str
    city: str
    country: str
    people: tuple[str, ...] = ()
    words: tuple[str, ...] = ()  # what smart search "sees"


@dataclass
class AlbumRow:
    name: str
    assets: list[str] = field(default_factory=list)
    shared: bool = False
    owned: bool = True


class FakeImmich:
    """Just enough of Immich: albums, photos, named people, two searches and the
    three album writes. Nothing here can delete a photo, as in the adapter."""

    def __init__(self) -> None:
        self.photos: dict[str, Photo] = {}
        self.albums: dict[str, AlbumRow] = {}
        self.persons = {"alex": "per-1", "sam": "per-2"}
        self.writes: list[tuple] = []

    def add(self, *photos: Photo) -> None:
        for p in photos:
            self.photos[p.id] = p

    def _asset(self, p: Photo) -> immich_api.Asset:
        return immich_api.Asset(p.id, "IMAGE", p.taken, p.city, p.country, p.people)

    def _album(self, aid: str) -> immich_api.Album:
        a = self.albums[aid]
        return immich_api.Album(aid, a.name, len(a.assets), a.shared, a.owned, "", "")

    def _match(self, p: Photo, f: immich_api.Filters) -> bool:
        names = {n: pid for n, pid in self.persons.items()}
        ids = {names[n.lower()] for n in p.people if n.lower() in names}
        if not set(f.person_ids) <= ids:
            return False
        if f.place and (p.country if f.place_is_country else p.city) != f.place:
            return False
        if f.taken_after and p.taken < f.taken_after[:19]:
            return False
        if f.taken_before and p.taken > f.taken_before[:19]:
            return False
        if f.not_in_album and any(p.id in a.assets for a in self.albums.values()):
            return False
        return True

    def install(self, monkeypatch) -> None:
        im = immich_api
        monkeypatch.setattr(im, "me", lambda c=None: "u-1")
        monkeypatch.setattr(
            im, "people", lambda c=None: {n: pid for n, pid in self.persons.items()}
        )
        monkeypatch.setattr(
            im, "albums", lambda c=None: [self._album(a) for a in self.albums]
        )
        monkeypatch.setattr(
            im,
            "album_assets",
            lambda aid, c=None: (
                self._album(aid),
                [self._asset(self.photos[i]) for i in self.albums[aid].assets],
            ),
        )
        monkeypatch.setattr(
            im,
            "search",
            lambda f, limit=2000, c=None: [
                self._asset(p) for p in self.photos.values() if self._match(p, f)
            ][:limit],
        )

        def smart(query, f, limit=200, c=None):
            hits = [p for p in self.photos.values() if self._match(p, f)]
            hits = [p for p in hits if query in p.words]
            return [self._asset(p) for p in hits][:limit]

        def create(name, c=None):
            aid = f"alb-{len(self.albums) + 1}"
            self.albums[aid] = AlbumRow(name)
            self.writes.append(("create", name))
            return aid

        def add(aid, ids, c=None):
            new = [i for i in ids if i not in self.albums[aid].assets]
            self.albums[aid].assets += new
            self.writes.append(("add", aid, tuple(new)))
            return new

        def remove(aid, ids, c=None):
            gone = [i for i in ids if i in self.albums[aid].assets]
            self.albums[aid].assets = [
                i for i in self.albums[aid].assets if i not in ids
            ]
            self.writes.append(("remove", aid, tuple(gone)))
            return len(gone)

        monkeypatch.setattr(im, "smart", smart)
        monkeypatch.setattr(im, "create_album", create)
        monkeypatch.setattr(im, "add_to_album", add)
        monkeypatch.setattr(im, "remove_from_album", remove)

    # the person, in the Immich app
    def prune(self, album_name: str, *ids: str) -> None:
        aid = self.id_of(album_name)
        self.albums[aid].assets = [i for i in self.albums[aid].assets if i not in ids]

    def id_of(self, name: str) -> str:
        return next(a for a, row in self.albums.items() if row.name == name)

    def assets(self, name: str) -> list[str]:
        return sorted(self.albums[self.id_of(name)].assets)
