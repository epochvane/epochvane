from collections.abc import Iterable, Iterator

from epochvane.resources import Resource


class ResourceNotFound(LookupError):
    pass


class DuplicateResource(ValueError):
    pass


class ResourceStore:
    def __init__(self, resources: Iterable[Resource] = ()) -> None:
        self._items: dict[tuple[str, str, str], Resource] = {}
        for resource in resources:
            if resource.key in self._items:
                raise DuplicateResource("/".join(resource.key))
            self._items[resource.key] = resource

    def get[T: Resource](self, kind: type[T], name: str, namespace: str) -> T:
        key = (kind.model_fields["kind"].default, namespace, name)
        try:
            return self._items[key]
        except KeyError:
            raise ResourceNotFound("/".join(key)) from None

    def all[T: Resource](self, kind: type[T]) -> list[T]:
        name = kind.model_fields["kind"].default
        return [r for r in self._items.values() if r.kind == name]

    def __len__(self) -> int:
        return len(self._items)

    def __iter__(self) -> Iterator[Resource]:
        return iter(self._items.values())
