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


class SnapshotListSerializer(serializers.ModelSerializer):
    class Meta:
        model = Snapshot
        fields = ("id", "created_at")


class SnapshotDetailSerializer(serializers.ModelSerializer):
    prices = CoinPriceSerializer(many=True, read_only=True)

    class Meta:
        model = Snapshot
        fields = ("id", "created_at", "prices")
