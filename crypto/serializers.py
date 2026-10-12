from rest_framework import serializers

from .models import CoinPrice, Snapshot


class CoinPriceSerializer(serializers.ModelSerializer):
    class Meta:
        model = CoinPrice
        fields = (
            "id",
            "name",
            "symbol",
            "price",
            "change_24h",
            "total_volume",
            "market_cap",
        )


class CoinHistorySerializer(serializers.ModelSerializer):
    created_at = serializers.DateTimeField(source="snapshot.created_at", read_only=True)

    class Meta:
        model = CoinPrice
        fields = (
            "id",
            "snapshot",
            "created_at",
            "name",
            "symbol",
            "price",
            "change_24h",
            "total_volume",
            "market_cap",
        )


class SnapshotListSerializer(serializers.ModelSerializer):
    class Meta:
        model = Snapshot
        fields = ("id", "created_at")


class SnapshotDetailSerializer(serializers.ModelSerializer):
    prices = CoinPriceSerializer(many=True, read_only=True)

    class Meta:
        model = Snapshot
        fields = ("id", "created_at", "prices")


class WatchlistItemSerializer(serializers.Serializer):
    id = serializers.IntegerField(read_only=True)
    # Исходный тип и пробелы сохраняются для проверки symbol в сервисе.
    symbol = serializers.JSONField(allow_null=True)
