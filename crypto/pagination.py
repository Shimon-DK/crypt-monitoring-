from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from typing import TypeVar, cast

from django.core.paginator import InvalidPage
from django.db.models import Model, Q, QuerySet
from django.utils.timezone import is_naive
from rest_framework.exceptions import NotFound
from rest_framework.pagination import Cursor, CursorPagination, PageNumberPagination
from rest_framework.request import Request
from rest_framework.utils.urls import remove_query_param
from rest_framework.views import APIView

from .models import CoinPrice

_Model = TypeVar("_Model", bound=Model)
_Row = TypeVar("_Row")


class PortfolioPageNumberPagination(PageNumberPagination):
    """Стандартные ссылки PageNumberPagination для SQL-страницы сервиса."""

    def get_page_window(self, request: Request, count: int) -> tuple[int, int]:
        self.request = request
        self.page_size = self.get_page_size(request)
        if self.page_size is None:
            raise RuntimeError("Для портфеля должен быть задан размер страницы")

        paginator = self.django_paginator_class(range(count), self.page_size)
        page_number = self.get_page_number(request, paginator)
        try:
            self.page = paginator.page(page_number)
        except InvalidPage as exc:
            raise NotFound(self.invalid_page_message) from exc
        self.display_page_controls = paginator.num_pages > 1
        return self.page_size, (self.page.number - 1) * self.page_size


class CoinHistoryCursorPagination(CursorPagination):
    ordering = ("snapshot__created_at", "snapshot_id", "id")

    def paginate_queryset(
        self,
        queryset: QuerySet[_Model, _Row] | Sequence[_Row],
        request: Request,
        view: APIView | None = None,
    ) -> list[_Row] | None:
        self.request = request
        self.page_size = self.get_page_size(request)
        if not self.page_size:
            return None
        # Общий BasePagination допускает Sequence, курсор работает с QuerySet.
        queryset = cast(QuerySet[_Model, _Row], queryset)
        self.base_url = request.build_absolute_uri()
        self.cursor = self.decode_cursor(request)
        self.empty_page_position: str | None = None
        reverse = self.cursor.reverse if self.cursor else False
        base_queryset = queryset
        boundary: Q | None = None
        if self.cursor:
            if self.cursor.offset or self.cursor.position is None:
                raise NotFound(self.invalid_cursor_message)
            # В stubs DRF позиция ошибочно объявлена как int; в runtime это str.
            created_at, snapshot_id, coin_id = self._decode_position(
                cast(str, self.cursor.position)
            )
            lookup = "lt" if reverse else "gt"
            # Q задает только границу курсора, а фильтры монет применяет FilterSet.
            boundary = (
                Q(**{f"snapshot__created_at__{lookup}": created_at})
                | Q(
                    snapshot__created_at=created_at,
                    **{f"snapshot_id__{lookup}": snapshot_id},
                )
                | Q(
                    snapshot__created_at=created_at,
                    snapshot_id=snapshot_id,
                    **{f"id__{lookup}": coin_id},
                )
            )
            queryset = queryset.filter(boundary)
        ordering = ["-" + field if reverse else field for field in self.ordering]
        results = list(queryset.order_by(*ordering)[: self.page_size + 1])
        self.page = results[: self.page_size]
        more = len(results) > self.page_size
        if not self.page and self.cursor:
            assert boundary is not None
            self._recover_empty_page(base_queryset, boundary, reverse, self.page_size)
        elif reverse:
            self.page.reverse()
            self.has_next = True
            self.has_previous = more
        else:
            self.has_next = more
            self.has_previous = self.cursor is not None
        self.display_page_controls = bool(self.has_next or self.has_previous)
        return self.page

    def _recover_empty_page(
        self,
        queryset: QuerySet[_Model, _Row],
        boundary: Q,
        reverse: bool,
        page_size: int,
    ) -> None:
        # Обратная страница включает уцелевшую границу пустого диапазона.
        ordering = [field if reverse else "-" + field for field in self.ordering]
        recovery = list(queryset.exclude(boundary).order_by(*ordering)[: page_size + 1])
        self.has_next = reverse and bool(recovery)
        self.has_previous = not reverse and bool(recovery)
        if len(recovery) > page_size:
            self.empty_page_position = self._position(cast(CoinPrice, recovery[-1]))

    def _decode_position(self, position: str) -> tuple[datetime, int, int]:
        try:
            values = json.loads(position)
            if not isinstance(values, list) or len(values) != 3:
                raise ValueError
            created_at = datetime.fromisoformat(values[0])
            if is_naive(created_at) or any(
                type(value) is not int or not 0 < value < 2**63 for value in values[1:]
            ):
                raise ValueError
            return created_at, values[1], values[2]
        except (TypeError, ValueError, OverflowError):
            raise NotFound(self.invalid_cursor_message) from None

    @staticmethod
    def _position(coin: CoinPrice) -> str:
        return json.dumps(
            [coin.snapshot.created_at.isoformat(), coin.snapshot_id, coin.pk],
            separators=(",", ":"),
        )

    def _link(self, reverse: bool) -> str | None:
        if not (self.has_previous if reverse else self.has_next):
            return None
        position: str | None
        if self.page:
            position = self._position(self.page[0] if reverse else self.page[-1])
        else:
            assert self.cursor is not None and self.base_url is not None
            if self.empty_page_position is None:
                return remove_query_param(self.base_url, self.cursor_query_param)
            position = self.empty_page_position
            reverse = self.cursor.reverse
        # Runtime Cursor принимает строку; stubs ошибочно требуют int.
        return self.encode_cursor(Cursor(offset=0, reverse=reverse, position=position))  # type: ignore[arg-type]

    def get_next_link(self) -> str | None:
        return self._link(reverse=False)

    def get_previous_link(self) -> str | None:
        return self._link(reverse=True)
