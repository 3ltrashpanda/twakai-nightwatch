from __future__ import annotations

from dataclasses import dataclass

from event_pipeline.confirmation_sources.base import ConfirmationObservation, ConfirmationSource


@dataclass
class SourceFailure:
    source: str
    error: str
    pair: str | None = None


class ConfirmationCollector:
    def __init__(self, sources: list[ConfirmationSource]) -> None:
        self.sources = sources

    def collect(
        self,
        pairs: list[str],
    ) -> tuple[list[ConfirmationObservation], list[SourceFailure]]:
        observations: list[ConfirmationObservation] = []
        failures: list[SourceFailure] = []
        for source in self.sources:
            try:
                observations.extend(source.collect(pairs))
                failures.extend(
                    SourceFailure(
                        source=source.source_name,
                        pair=failure.get("pair"),
                        error=failure["error"],
                    )
                    for failure in getattr(source, "collection_failures", [])
                )
            except Exception as exc:
                failures.append(SourceFailure(source=source.source_name, error=str(exc)))
        return observations, failures
