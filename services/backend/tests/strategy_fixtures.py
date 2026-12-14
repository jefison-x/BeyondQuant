"""Strategy payloads shared by API tests and isolated browser seeds without app startup."""


def momentum_strategy() -> dict[str, object]:
    return {
        "strategy_id": "MomentumStrategy",
        "name": "Momentum",
        "category": "momentum",
        "description": "A bounded strategy fixture.",
        "parameters": {"lookback": 20},
        "parameter_schema": {"lookback": {"type": "integer", "minimum": 1}},
        "source_type": "python_script",
        "script": "class CustomStrategy:\n    def generate_signals(self, data, parameters=None):\n        return {}",
    }
