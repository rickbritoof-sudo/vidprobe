# vidprobe

Mede um vídeo antes de o descrever. Cortes exactos ao frame, separação
entre corte / flash / fade / movimento de câmara, e folhas de contacto com
o número do frame queimado na imagem — para que nenhuma afirmação sobre um
vídeo seja inventada.

```
python vidprobe.py scan video.mp4 -o out
```

Requisitos: **Python 3.9+** e **ffmpeg 5.0+** no PATH. Mais nada. Sem numpy,
sem OpenCV, sem PyAV, sem rede.

```
https://github.com/rickbritoof-sudo/vidprobe
```

---

## Isto é uma skill ou um plugin?

É uma **skill**: uma pasta com um `SKILL.md` que um agente lê. Não há
build, não há instalação, não há servidor. Copiar a pasta é instalar.

A diferença que importa:

| | o que é | viaja como |
|---|---|---|
| **Skill** | texto que entra no contexto do agente | pasta |
| **Plugin** | embalagem + permissões + actualizações | pacote |
| **Tool/MCP** | capacidade executável | servidor |

Esta é skill **e** código. O `SKILL.md` diz ao agente o que fazer; o
`vidprobe.py` faz a medição. Um agente que leia só o `SKILL.md` sabe o que
perguntar mas não mede nada. Um agente que corra só o `.py` mede mas não
sabe interpretar. Os dois juntos são o produto.

---

## Instalação

### 1. Como skill global (OpenCode)

```powershell
$dst = "$env:USERPROFILE\.config\opencode\skills\vidprobe"
New-Item -ItemType Directory -Force -Path $dst | Out-Null
Copy-Item .\* -Destination $dst -Recurse -Force
```

Fica disponível em qualquer sessão, em qualquer pasta.

### 2. Como skill de projecto (Claude Code, Codex, Cursor)

```powershell
$dst = "C:\caminho\do\projecto\.agents\skills\vidprobe"
New-Item -ItemType Directory -Force -Path $dst | Out-Null
Copy-Item .\* -Destination $dst -Recurse -Force
```

### Linux / macOS

```bash
# skill global (OpenCode); para projecto, troca o destino por
# .agents/skills/vidprobe dentro do repositório
dst="$HOME/.config/opencode/skills/vidprobe"
mkdir -p "$dst" && cp -R ./* "$dst"/
```

### 3. Sem skill nenhuma

O script funciona sozinho. Um agente que saiba correr comandos usa-o:

```bash
python vidprobe.py scan video.mp4 -o out
```

---

## Uso

```bash
# passagem completa: metadados, cortes, fades, cenas, folhas
python vidprobe.py scan video.mp4 -o out

# limiares de tempo são SEGUNDOS desde a 1.0.4 (--min-scene 0.4, não 12;
# antes eram contagens de frames calibradas a 30 fps)
python vidprobe.py scan video.mp4 -o out --min-scene 0.4 --merge-gap 0.5

# folha de contacto de frames à escolha
python vidprobe.py sheet video.mp4 519-534 -o out/detalhe.jpg

# áudio cortado por ÍNDICE DE FRAME
python vidprobe.py audio video.mp4 0-300,600-900 -o out/audio

# metadados + sha256, sem descodificar
python vidprobe.py verify video.mp4

# teste de regressão (gera o próprio clipe, não precisa de fixture)
python test_vidprobe.py
```

Saída:

```
out/relatorio.md    tabela de cenas em segundos decimais
out/cenas.json      metadados + segmentação completa
out/manifest.json   o que o modelo deve ler, e em que ordem
out/folhas/*.jpg              folhas gerais
out/folhas/denso_NN.jpg       folha densa das cenas com mais de 6 s
out/probes/probe_NN.jpg       ±3 frames consecutivos em cada marca
out/metrics.tsv               uma linha por frame: YAVG, YDIF, median, local, tile, scene
```

---

## O que ele não faz

- **Não lê texto.** Aponta onde olhar. A leitura é do modelo.
- **Não transcreve áudio.** Corta por frame e entrega WAV.
- **Não entende conteúdo.** Sabe onde os planos mudam, não o que está neles.
- **Não apanha crossfades suaves** entre texturas parecidas. Está na
  lista de limites, não escondido.

---

## 1.0.1 — a correção que veio do campo

A 1.0.0 dava **duas células por cena**, qualquer que fosse o comprimento.
Num vídeo de 49 s: 32 células, 46 frames entre vizinhas, e uma cena de 14 s
com duas amostras a 7 s de distância. Um agente que a usou escreveu "não sei"
para metade do vídeo — com razão, não havia nada para olhar.

A 1.0.1 amostra por **tempo**: 1 célula por 1,2 s, mínimo 2 por cena. No
mesmo ficheiro são **55 células, 1 por 0,90 s**. Cenas com mais de 6 s recebem
uma folha densa a 1 célula por 0,4 s, gerada pelo `scan` — não depende de o
agente se lembrar de pedir. A folha densa revelou uma transição entre os
frames 389 e 401 que a mediana não marca (3–8, limiar 11).

Tempo de execução no ficheiro de teste: **19,8 s** (era 13,2 s; as folhas
densas custam ~6,6 s). O teste passa a verificar também a densidade — com
funções puras, sem ffmpeg.

---

## 1.0.2 — o que a skill de reconstrução ensinou

Três regras importadas e medidas:

1. **Tempo truncado, não arredondado.** `round(83/30, 2)` dá `2.767`, que é o frame 84. Passou a ser `2.766666`. O `fps` mantém a fracção de origem (`30000/1001` não vira `29.97`) e a duração do filme é `frames / fps`, não o comprimento do áudio.
2. **Frames consecutivos em cada marca.** `probes/` tem ±3 frames em torno de cada corte, fade e suspeito. É aí que um flash de 1 frame, um blur no corte e a direcção de uma entrada existem — uma folha a 1 s não mostra.
3. **`suspects` separado de `cuts`.** Um quadrante 4×4 muda e fica mudado enquanto a mediana global não mexe. No ficheiro de teste apanha os frames 399–407 (local 48, mediana 3), a junta que os dois detectores perderam. Nunca é contado como corte.

Custo: as folhas passaram a ser descodificadas **numa única passagem** (`contact_sheets_batch`). A corrida que demorava 161,6 s com 10 folhas passou a **44,5 s**.

---

## 1.0.3 — correções de revisão

- `scene_scores` indexava pelo número de frame **depois** do `select`
  (o ffmpeg renumera o que sobrevive); agora o frame de origem vem do
  `pts_time`. Scores estavam colados nos frames errados.
- `probe` sobrevive a `r_frame_rate 0/0` (fallback `avg_frame_rate`),
  avisa VFR e `start_time` deslocado, respeita rotação de telemóvel
  (largura/altura de exibição) e ignora `attached_pic`.
- `sheet`/`audio`: entrada validada, ordenada e deduplicada; frame
  além do fim e spans invertidos são erro limpo (exit 2), sem
  traceback e sem folha com rótulos deslocados.
- `median_diffs` e `audio_slice` em streaming: ficheiro longo já não
  entra inteiro em RAM.
- Limiares ajustáveis no `scan` (`--med-cut`, `--min-scene`,
  `--merge-gap`, `--fade-window`, `--fade-drift`, `--local-suspect`);
  o que foi usado fica registado em `cenas.json`.
- Artefactos levam só o nome do ficheiro, não o caminho absoluto.

## 1.0.4 — limiares em tempo, não em frames

`MIN_SCENE`, `MERGE_GAP`, `FADE_WINDOW` e `SUSPECT_MIN` nasceram como
contagens de frames no clipe de calibração a 30 fps (12 / 15 / 15 / 6).
Como contagens, mudavam pela metade a 60 fps e esticavam a 24. Agora
são segundos — `MIN_SCENE_SEC` 0,4 · `MERGE_GAP_SEC` 0,5 ·
`FADE_WINDOW_SEC` 0,5 · `SUSPECT_MIN_SEC` 0,2 — convertidos por vídeo
(arredonda meio para cima, mínimo 1 frame). A 30 fps, e em NTSC
30000/1001, os frames efetivos são exatamente os calibrados; a 24 fps
são 10 / 12 / 12 / 5 e a 60 fps 24 / 30 / 30 / 12.

- **Quebra de compatibilidade:** as flags mantiveram o nome e mudaram
  de unidade. `--min-scene 12` significava 12 frames e agora significa
  12 segundos; o equivalente é `--min-scene 0.4`. Idem `--merge-gap` e
  `--fade-window`. Nova flag `--suspect-min` (segundos).
- `thresholds` no `cenas.json` regista os segundos (`*_SEC`) e
  `effective_frames`, os frames que eles significaram na taxa do vídeo.

## Sobre reprodutibilidade

Esta ferramenta é determinística em relação ao **input** e às **versões
das ferramentas**. Não é determinística em relação ao modelo que a usa.

Números medidos, não prometidos:

- O mesmo ficheiro, o mesmo modelo, quatro iteracções de limiar: **17, 11,
  14 e 16 cenas**. A variação veio da escolha da estatística e das portas
  de fade, não do vídeo. A versão embarcada devolve **16**.
- `metrics.tsv` é **idêntico byte a byte** entre duas execuções na mesma
  máquina. Isso está no teste.
- Entre builds diferentes do ffmpeg, uma fronteira pode andar ±1 frame,
  porque o arredondamento do `swscale` não é garantido igual.

Portanto: **medições portam, descrições não.** Um modelo diferente que
corra este script no mesmo ficheiro obtém as mesmas fronteiras. O que ele
escreve sobre elas é linguagem, e linguagem não se reproduz.

---

## Estrutura

```
vidprobe/
├── SKILL.md          contrato para o agente (inglês, universal)
├── README.md         este ficheiro
├── CALIBRATION.md    de onde vem cada limiar, com os números medidos
├── vidprobe.py        medição: ffmpeg + stdlib
└── test_vidprobe.py   regressão: gera o próprio clipe sintético
```

O teste gera um clipe de 6 s com um flash branco de 2 frames e um corte
seco aos 3 s. Exige que o flash seja **rejeitado** e o corte **mantido**.
Se esse teste falhar, a tese central da ferramenta é falsa.

---

## Licença

MIT. Usa, forka, melhora. Se mudares um limiar, corre o teste.
