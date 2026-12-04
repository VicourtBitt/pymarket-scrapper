"""Read-only access to the external target table.

Only portable SQL is used (equality, ``lower()``, escaped ``LIKE``) so the same
configuration works on any SQLAlchemy-supported engine. Engine-specific
narrowing (``pg_trgm``) is used only when available and otherwise skipped.
"""

import logging
from typing import Any, Optional

from sqlalchemy import Engine, MetaData, Table, create_engine, func, or_, select, text

from identity.config import IdentityConfig, NarrowingStep
from identity.normalize import casefold, formatted_cnpj, normalize

logger = logging.getLogger("pymarket_scrapper.identity.source")

ExternalRow = dict[str, Any]


class ExternalSource:
    """Shortlist external rows for a local record. Never writes."""

    def __init__(self, config: IdentityConfig, url_or_engine: "str | Engine") -> None:
        self.config = config
        self.engine = (
            url_or_engine if isinstance(url_or_engine, Engine) else create_engine(url_or_engine)
        )
        if self.engine.dialect.name == "postgresql":
            # Defense in depth: the credentials should already be read-only.
            self.engine = self.engine.execution_options(postgresql_readonly=True)
        target = config.target
        self.table = Table(
            target.table, MetaData(), schema=target.schema_, autoload_with=self.engine
        )
        missing = [
            column
            for column in [*target.key_columns, *target.fields.values(), *target.where]
            if column not in self.table.c
        ]
        if missing:
            raise ValueError(
                f"External table {self.table.fullname!r} has no column(s): {', '.join(missing)}"
            )
        self._pg_trgm: Optional[bool] = None

    def close(self) -> None:
        """Release the external connection pool."""
        self.engine.dispose()

    # ------------------------------------------------------------------ public
    def candidates(self, local: dict[str, Any]) -> list[ExternalRow]:
        """Return up to ``max_candidates * 4`` distinct rows for scoring."""
        budget = self.config.max_candidates * 4
        found: dict[str, ExternalRow] = {}
        with self.engine.connect() as connection:
            for step in self.config.narrowing:
                if len(found) >= budget:
                    break
                clause = self._clause(step, local.get(step.field), connection)
                if clause is None:
                    continue
                statement = self._select().where(clause, *self._fixed_conditions()).limit(budget)
                if step.strategy == "pg_trgm":
                    statement = statement.order_by(
                        func.similarity(self._column(step.field), str(local[step.field])).desc()
                    )
                for row in connection.execute(statement).mappings():
                    record = self._external_record(row)
                    found.setdefault(record["key"], record)
        return list(found.values())[:budget]

    # ---------------------------------------------------------------- helpers
    def _column(self, field: str) -> Any:
        return self.table.c[self.config.target.fields[field]]

    def _select(self) -> Any:
        target = self.config.target
        columns = [self.table.c[column].label(f"__key_{index}__")
                   for index, column in enumerate(target.key_columns)]
        columns += [self.table.c[column].label(field) for field, column in target.fields.items()]
        return select(*columns)

    def _fixed_conditions(self) -> list[Any]:
        """``target.where`` as bound-parameter conditions (portable SQL)."""
        conditions = []
        for column, value in self.config.target.where.items():
            if isinstance(value, list):
                conditions.append(self.table.c[column].in_(value))
            else:
                conditions.append(self.table.c[column] == value)
        return conditions

    def _external_record(self, row: Any) -> ExternalRow:
        target = self.config.target
        # Trim each part: legacy CHAR columns pad values with spaces.
        parts = [str(row[f"__key_{index}__"]).strip() for index in range(len(target.key_columns))]
        data = {key: _jsonable(value) for key, value in row.items() if not key.startswith("__key_")}
        return {"key": target.key_separator.join(parts), "fields": data}

    def _clause(self, step: NarrowingStep, value: Any, connection: Any) -> Any:
        """The step's condition on its own column OR any ``also_against`` column."""
        clauses = [
            clause for clause in (
                self._column_clause(step, value, connection, self._column(field))
                for field in [step.field, *step.also_against]
            ) if clause is not None
        ]
        return or_(*clauses) if len(clauses) > 1 else (clauses[0] if clauses else None)

    def _column_clause(self, step: NarrowingStep, value: Any, connection: Any, column: Any) -> Any:
        if value is None or (isinstance(value, (list, tuple)) and not value):
            return None
        values = value if isinstance(value, (list, tuple)) else [value]

        if step.strategy == "exact":
            options = set()
            for item in values:
                for variant in step.variants:
                    if variant == "raw":
                        options.add(str(item).strip())
                    elif variant == "normalized":
                        options.add(normalize(step.normalize, item))
                    elif variant == "formatted_cnpj":
                        options.add(formatted_cnpj(item))
            options.discard(None)
            options.discard("")
            return column.in_(sorted(options)) if options else None

        lowered = func.lower(column)
        if step.strategy == "prefix":
            prefixes = set()
            for item in values:
                # Query both accented and unaccented forms: the external column
                # cannot be normalized portably.
                for form in {casefold(item), normalize(step.normalize, item)}:
                    if form and len(form) >= min(step.length, 3):
                        prefixes.add(form[: step.length])
            return or_(*[lowered.startswith(p, autoescape=True) for p in sorted(prefixes)]) if prefixes else None

        if step.strategy == "tokens":
            tokens: list[str] = []
            for item in values:
                for form in (casefold(item), normalize(step.normalize, item)):
                    for token in (form or "").split():
                        if len(token) >= step.min_token_length and token not in tokens:
                            tokens.append(token)
            # The longest tokens are usually the most distinctive.
            chosen = sorted(tokens, key=len, reverse=True)[: step.max_tokens * 2]
            return or_(*[lowered.contains(t, autoescape=True) for t in chosen]) if chosen else None

        if step.strategy == "pg_trgm":
            if not self._trigram_available(connection):
                return None
            return func.similarity(column, str(values[0])) > step.threshold
        raise ValueError(f"Unknown narrowing strategy {step.strategy!r}")

    def _trigram_available(self, connection: Any) -> bool:
        if self._pg_trgm is None:
            self._pg_trgm = False
            if self.engine.dialect.name == "postgresql":
                self._pg_trgm = bool(
                    connection.execute(
                        text("SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'")
                    ).first()
                )
            if not self._pg_trgm:
                logger.info("pg_trgm narrowing skipped: extension not available")
        return self._pg_trgm


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)

