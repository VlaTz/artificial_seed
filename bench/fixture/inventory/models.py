from dataclasses import dataclass, field


@dataclass
class Product:
    sku: str
    name: str
    category: str
    price: float
    qty: int
    reorder_level: int = 0


@dataclass
class StockItem:
    sku: str
    on_hand: int
    reserved: int = 0

    @property
    def available(self) -> int:
        return self.on_hand - self.reserved


@dataclass
class OrderLine:
    sku: str
    unit_price: float
    quantity: int


@dataclass
class Order:
    id: str
    lines: list[OrderLine] = field(default_factory=list)
    discount_percent: float = 0.0
    tax_rate: float = 0.0  # 0.2 means 20 %
