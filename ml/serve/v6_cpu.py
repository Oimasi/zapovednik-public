"""Запуск CPU-релиза v6 из полного комплекта локальных чекпойнтов."""

from functools import partial
from pathlib import Path
from unittest.mock import patch


def checkpoint_for_model(state, expected):
    if 'encoder.layer.0.attention.attention.query.weight' not in expected:
        return state
    aliases = {'q_proj': 'attention.query', 'k_proj': 'attention.key',
               'v_proj': 'attention.value', 'o_proj': 'output.dense'}
    renamed = {'.'.join(aliases.get(part, part) for part in key.split('.')): value
               for key, value in state.items()}
    if len(renamed) != len(state):
        raise ValueError('Неоднозначные имена параметров чекпойнта v6')
    return renamed


def main():
    import model_server
    import torch
    from reid.detect import HorseDetector
    from transformers import AutoModel, Dinov2Config

    config = Dinov2Config.from_json_file(str(Path(__file__).with_name('v6-dinov2-large.json')))
    torch.set_num_threads(4)
    torch.set_num_interop_threads(1)
    original_load = torch.nn.Module.load_state_dict

    def architecture(repo, **kwargs):
        if repo != 'facebook/dinov2-large' or kwargs:
            raise ValueError(f'Чекпойнты v6 несовместимы с {repo}')
        return AutoModel.from_config(config)

    def load_weights(model, state, strict=True, **kwargs):
        if getattr(model, 'config', None) is config:
            state = checkpoint_for_model(state, model.state_dict())
            strict = True
        return original_load(model, state, strict=strict, **kwargs)

    detector = partial(HorseDetector, weights=str(Path('yolo11x-seg.pt').resolve()), device='cpu')
    with patch.object(AutoModel, 'from_pretrained', architecture), \
            patch.object(torch.nn.Module, 'load_state_dict', load_weights), \
            patch.object(model_server, 'HorseDetector', detector):
        model_server.main()


if __name__ == '__main__':
    main()
