"""Small stand-ins for the transformers and timm pieces the vendored BiRefNet code imports.

The model only needs plain attribute holders and an nn.Module base, plus timm's three helpers;
inference never uses transformers' loading machinery or stochastic depth.
"""
import collections.abc

from torch import nn


class PretrainedConfig:
    """Stand-in for transformers.PretrainedConfig: just stores keyword arguments as attributes."""

    def __init__(self, **kwargs):
        for key, value in kwargs.items():
            setattr(self, key, value)


class PreTrainedModel(nn.Module):
    """Stand-in for transformers.PreTrainedModel: a plain nn.Module that keeps its config."""

    def __init__(self, config):
        super().__init__()
        self.config = config

    def post_init(self):
        """transformers initialises weights here; ours always come from a checkpoint."""


def to_2tuple(x):
    if isinstance(x, collections.abc.Iterable) and not isinstance(x, str):
        return tuple(x)
    return (x, x)


def trunc_normal_(tensor, mean=0.0, std=1.0, a=-2.0, b=2.0):
    return nn.init.trunc_normal_(tensor, mean, std, a, b)


class DropPath(nn.Module):
    """Stochastic depth (timm.layers.DropPath); an identity at inference time."""

    def __init__(self, drop_prob=0.0, scale_by_keep=True):
        super().__init__()
        self.drop_prob = drop_prob
        self.scale_by_keep = scale_by_keep

    def forward(self, x):
        if self.drop_prob == 0.0 or not self.training:
            return x
        keep = 1 - self.drop_prob
        mask = x.new_empty((x.shape[0],) + (1,) * (x.ndim - 1)).bernoulli_(keep)
        if keep > 0 and self.scale_by_keep:
            mask.div_(keep)
        return x * mask
