# Limpador MbiZ

Ferramenta local para remover metadados de cópias de arquivos JPG, PNG e MP4, um por vez ou em lote. Não envia mídia a serviços externos e não modifica os arquivos originais.

## Como usar

Requisitos: Python 3.8 ou mais recente e Pillow para imagens. Para MP4, instale também FFmpeg e FFprobe e coloque os dois no PATH.

```bash
python -m pip install -r requirements.txt
python limpador.py --verificar
python limpador.py
```

Abra [http://127.0.0.1:8765](http://127.0.0.1:8765). Arraste seus arquivos para o painel, limpe o lote e baixe as cópias individualmente ou em ZIP. Se preferir trabalhar sem navegador, coloque os arquivos na pasta `entrada` e rode `python limpador.py --pasta`. A pasta padrão é `~/.local/share/mbiz-limpador`; a variável de ambiente `MBIZ_LIMPEZA_HOME` permite escolher outra. As cópias ficam em `limpos`.

## Limites e privacidade

- Limites por arquivo: 32 MiB para imagens e 512 MiB para MP4.
- As fotos não são recomprimidas. A orientação e alguns dados técnicos de cor podem ser preservados.
- MP4 é reempacotado sem recodificar as faixas. Arquivos com faixas extras ou capa embutida podem ser recusados.
- A limpeza não garante anonimato: não remove informação visível na imagem, áudio falado nem todo tipo possível de metadado. Confira as cópias antes de compartilhar material sensível.
- O painel escuta só no próprio computador. Não o exponha à internet.

## Testes

```bash
python -m unittest discover -s tests -v
```

Os testes criam seus próprios arquivos sintéticos. O teste de vídeo roda quando FFmpeg e FFprobe estão disponíveis.
