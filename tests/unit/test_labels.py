from __future__ import annotations

from dataclasses import dataclass

import pytest

from github_reviewer.labels import all_labels, sync_labels


@dataclass
class _Label:
    name: str
    color: str | None
    description: str | None


class _FakeGitHub:
    def __init__(self, labels: list[_Label]) -> None:
        self.labels = {label.name: label for label in labels}
        self.created: list[str] = []
        self.updated: list[str] = []

    async def list_repo_labels(self, owner: str, repo: str) -> list[_Label]:
        return list(self.labels.values())

    async def create_label(
        self, owner: str, repo: str, name: str, color: str, description: str
    ) -> None:
        self.created.append(name)
        self.labels[name] = _Label(name, color, description)

    async def update_label(
        self, owner: str, repo: str, name: str, color: str, description: str
    ) -> None:
        self.updated.append(name)
        self.labels[name] = _Label(name, color, description)


@pytest.mark.asyncio
async def test_sync_labels_creates_missing_labels() -> None:
    gh = _FakeGitHub([])

    created, updated = await sync_labels(gh, "owner", "repo")

    assert created == len(all_labels())
    assert updated == 0
    assert set(gh.created) == {spec.name for spec in all_labels()}


@pytest.mark.asyncio
async def test_sync_labels_patches_changed_labels_only() -> None:
    specs = all_labels()
    first = specs[0]
    gh = _FakeGitHub(
        [
            _Label(first.name, "000000", first.description),
            *[_Label(spec.name, spec.color, spec.description) for spec in specs[1:]],
        ]
    )

    created, updated = await sync_labels(gh, "owner", "repo")

    assert created == 0
    assert updated == 1
    assert gh.updated == [first.name]


def test_all_labels_supports_custom_prefix() -> None:
    labels = all_labels("mate")

    assert labels
    assert all(label.name.startswith("mate/") for label in labels)
