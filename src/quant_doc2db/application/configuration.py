"""Bounded YAML loading without input echo, aliases, tags or duplicate keys."""

from collections.abc import Hashable
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError
from yaml.nodes import MappingNode
from yaml.tokens import (
    AliasToken,
    AnchorToken,
    FlowMappingStartToken,
    FlowSequenceStartToken,
    TagToken,
)

from quant_doc2db.contracts.config import AppConfig
from quant_doc2db.contracts.errors import ConfigError

MAX_CONFIG_BYTES = 131072


class ConfigLoader(yaml.SafeLoader):
    def construct_mapping(self, node: MappingNode, deep: bool = False) -> dict[Hashable, Any]:
        result: dict[Hashable, Any] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str):
                raise ConfigError("mapping_key_must_be_string")
            if key in result:
                raise ConfigError("duplicate_key")
            result[key] = self.construct_object(value_node, deep=deep)
        return result


def load_config(path: Path) -> AppConfig:
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_CONFIG_BYTES + 1)
    except OSError:
        raise ConfigError("file_unreadable") from None
    if len(raw) > MAX_CONFIG_BYTES:
        raise ConfigError("file_too_large")
    try:
        text = raw.decode("utf-8")
        flow_count = 0
        for token in yaml.scan(text):
            if isinstance(token, (AliasToken, AnchorToken, TagToken)):
                raise ConfigError("yaml_alias_anchor_or_tag_forbidden")
            if isinstance(token, (FlowMappingStartToken, FlowSequenceStartToken)):
                flow_count += 1
                if flow_count > 128:
                    raise ConfigError("yaml_structure_too_complex")
        data = yaml.load(text, Loader=ConfigLoader)
        return AppConfig.model_validate(data)
    except (UnicodeError, yaml.YAMLError, RecursionError):
        raise ConfigError("yaml_invalid") from None
    except ValidationError:
        # ValidationError includes invalid values, potentially credentials.
        raise ConfigError("schema_validation_failed") from None
