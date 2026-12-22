"""Interface between the template catalog and its independent renderers."""

from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Generic, Protocol, Sequence, TypeVar


@dataclass(frozen=True)
class StudioLayout:
    public_id: str
    title: str
    description: str
    thumbnail: str
    min_files: int = 1
    preview_pdf: str | None = None
    asset_directory: Path | None = None


Resume = TypeVar("Resume")
RendererInput = TypeVar("RendererInput", contravariant=True)


class DocumentRenderer(Protocol[RendererInput]):
    def __call__(
        self,
        data: RendererInput,
        template_path: Path,
        output_path: Path,
        *,
        additional_details: Sequence[str],
    ) -> Path: ...


@dataclass(frozen=True)
class ResumeTemplate(Generic[Resume]):
    master: Path
    filename: Callable[[Resume], str]
    renderer: DocumentRenderer[Resume]
    evidence_mapper: Callable[[list], Resume] | None = None
    studio: StudioLayout | None = None
    export_cli_pdf: bool = False

    def write(self, data, folder, *, master=None, additional_details=()):
        destination = Path(folder) / self.filename(data)
        return self.renderer(
            data,
            self.master if master is None else master,
            destination,
            additional_details=additional_details,
        )
