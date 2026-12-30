<p align="center">
  <img src="data/icons/hicolor/512x512/apps/io.github.tamikhui.Artwaita.png" width="112" alt="Ícone do aplicativo Artwaita">
</p>

<h1 align="center">Artwaita</h1>

<p align="center">
  <strong>Explore a coleção do Art Institute of Chicago — mesmo offline.</strong>
</p>

<p align="center">
  <a href="https://flatpark.org/apps/io.github.tamikhui.Artwaita/"><img src="https://img.shields.io/badge/Get%20it%20on-FlatPark-4a86cf?style=for-the-badge&logo=flatpak&logoColor=white" alt="Get it on FlatPark"></a>
</p>

<p align="center">
  <a href="https://github.com/TamikHui/Artwaita/actions/workflows/tests.yml"><img src="https://github.com/TamikHui/Artwaita/actions/workflows/tests.yml/badge.svg" alt="Tests"></a>
</p>

<p align="center">
  <a href="README.md">English</a> ·
  <a href="README.ru.md">Русский</a> ·
  <a href="README.pt-BR.md">Português (Brasil)</a>
</p>


Uma galeria nativa do GNOME com toda a coleção do Art Institute of Chicago — mais de 100.000 obras com imagens.

Desenvolvido com GTK 4, libadwaita e Python (PyGObject), e empacotado como Flatpak.

- A coleção é baixada em segundo plano pela API do museu e armazenada no seu dispositivo (`~/.local/share/artwaita/catalog.sqlite3`), para que você possa navegar, pesquisar e filtrar sem conexão com a internet.
- Pesquise por título, artista, estilo, origem ou ano (sem distinção entre acentos).
- Filtre por estilo artístico; nas Preferências, você também pode exibir apenas obras em domínio público.
- Pesquisa por descrição (opcional, desativada por padrão): encontra obras pelo que elas retratam, em inglês ou russo. É necessário baixar o modelo uma única vez (346 MB). O recurso precisa de pacotes Python adicionais, incluídos no Flatpak e nos arquivos das versões lançadas. Consulte [Pesquisa por descrição](#pesquisa-por-descrição).
- Disponível em inglês, português do Brasil (Português (Brasil)) e russo (Русский). Por padrão, o aplicativo segue o idioma do sistema e usa inglês caso o idioma não seja compatível.
- Os cartões da grade exibem cada pintura por inteiro, sem cortes: uma área fixa de `240×200`, com uma margem de `8 px`, mantém as linhas alinhadas.
- Os favoritos são armazenados localmente em `~/.local/share/artwaita/favorites.json`. As imagens são salvas para uso offline e nunca são removidas do cache.
- Visualização de uma pintura em tela cheia: somente a imagem, sem barras nem botões. Abra pelo botão no cabeçalho, clicando na imagem ou pressionando `F11`. Para sair, clique novamente, pressione `Esc` ou `F11`. Ao abrir, o cursor desaparece após 1 segundo; depois disso, desaparece após 2 segundos sem movimento e volta imediatamente ao pressionar qualquer tecla. Movimentos menores que 5 px não fazem o cursor reaparecer.
- Amplie os detalhes na visualização em tela cheia: faça o gesto de pinça com dois dedos, pressione `+` / `-` ou mantenha `Ctrl` pressionado enquanto gira a roda do mouse (até 6×). Mova a imagem ampliada com o dedo, arrastando com o mouse ou usando a roda. A tecla `0` ou um toque ajusta a imagem à janela; outro toque sai da tela cheia.
- Salve imagens em alta resolução de obras em domínio público.
- Layout adaptável para computadores e celulares (a partir de 360 px de largura), seguindo o tema claro ou escuro do sistema. Em janelas estreitas, o seletor de visualização vai para a parte inferior e os botões da página de uma obra ficam empilhados verticalmente.
- O cache de imagens fica em `~/.cache/artwaita`; seu limite de tamanho pode ser definido nas Preferências.

## Como a coleção é carregada

- O aplicativo já inclui 36 obras (`data/artworks.json`), portanto funciona sem conexão à internet desde a primeira inicialização.
- Na primeira inicialização, o aplicativo baixa **um único arquivo** — uma cópia instantânea do catálogo (cerca de 12 MB, uma solicitação) — e o importa para o banco de dados em alguns segundos, enquanto a grade é preenchida. Essa cópia é gerada a partir dos dumps noturnos de dados do próprio museu (veja abaixo); o museu recomenda que quem precisa de todos os seus dados use esses dumps, em vez da API.
- Depois de carregar a cópia, o aplicativo consulta a API do museu (`https://api.artic.edu/api/v1/artworks`) somente para buscar as alterações feitas desde a criação dela, solicitando apenas os campos exibidos pelo aplicativo. São consultadas algumas páginas, começando pelas alterações mais recentes, até que três páginas consecutivas não contenham nada novo. O aplicativo mantém as obras que têm uma imagem.
- Sem uma cópia do catálogo, o aplicativo **não** percorre toda a coleção pela API (cerca de 1.300 solicitações), pois o museu pede que isso não seja feito. Em vez disso, mostra as obras disponíveis, informa que ainda não é possível baixar a coleção e procura a cópia novamente após uma hora e na próxima inicialização. Por isso, a cópia precisa ser publicada antes de uma nova versão. Somente quando `ARTWAITA_SNAPSHOT_URL=""` (modo de desenvolvimento) o aplicativo percorre a API página por página, com uma solicitação por segundo.
- **Uma conexão com franquia de dados** (como um ponto de acesso móvel ou um plano de dados, conforme identificado pelo `GNetworkMonitor` do sistema) adia o download grande. A linha de status informa “Download pausado em uma conexão limitada”. O processo é retomado automaticamente quando a conexão deixa de ser limitada ou assim que a opção *Baixar em conexões limitadas* é ativada nas Preferências (desativada por padrão). A opção *Atualizar coleção*, no menu, faz o download mesmo assim, uma vez. Se a conexão passar a ser limitada durante o download, ele para na página seguinte e continua dali. As verificações rápidas (algumas solicitações) e as imagens que você abre não são adiadas.
- **As imagens dos favoritos** seguem a mesma regra: uma obra em domínio público é salva para uso offline em tamanhos de até 3.200 pixels de largura (alguns megabytes por obra). Assim, enquanto a conexão é limitada e a opção está desativada, adicionar uma obra aos favoritos não inicia downloads adicionais — o cartão e a imagem de detalhes que você já visualizou estão no disco. Tudo o que ficou pendente é salvo quando a conexão deixa de ser limitada ou quando a opção é ativada (`src/artwaita/offline.py`).
- Nas inicializações seguintes, o aplicativo verifica apenas as alterações recentes (algumas solicitações), no máximo a cada duas semanas. A opção **Atualizar coleção**, no menu principal, faz isso imediatamente.
- As obras retiradas pelo museu são identificadas por uma verificação completa a cada 180 dias (`FULL_PASS_AFTER_S` em `sync.py`), já que as verificações rápidas não detectam retiradas. A verificação começa com uma cópia nova do catálogo: todas as obras nela contidas são registradas e, para cada obra local que não foi encontrada, o aplicativo consulta o museu pelo ID (100 por vez). Uma obra só é removida se o museu a deixar de fora de duas respostas consecutivas (uma resposta pode estar incompleta); uma resposta que omita muitas obras não é considerada confirmação. Os favoritos nunca são removidos. Se não for possível obter uma cópia, um catálogo que já funciona não justifica mil solicitações extras: a verificação fica para a próxima tentativa.
- **Atualizar coleção** nunca reinicia um primeiro download inacabado; continua de onde parou.
- Sem conexão, o aplicativo informa a situação e mostra o que está salvo. Ele continua tentando e retoma o processo quando a rede volta.
- A grade é virtualizada (`Gtk.GridView` em um modelo que lê o banco de dados em blocos), portanto o tamanho da coleção não afeta a velocidade nem o uso de memória. As imagens só são solicitadas para os cartões que podem estar visíveis.
- Somente imagens de obras em domínio público são oferecidas em alta resolução e para download, conforme solicitado pelo museu. A opção `public_domain_only` oculta todas as demais. As outras obras são exibidas em resolução menor (843 px de largura), e a página de detalhes informa essa limitação.
- Do AIC, são solicitados apenas os tamanhos recomendados pelo museu: 843 px e 1.686 px para imagens em domínio público (visualização em tela cheia, página de detalhes em uma tela com escala, favoritos offline e **Salvar imagem…**). Nunca são solicitadas imagens maiores nem os arquivos originais. Uma imagem grande recebe `LARGE_TIMEOUT` segundos e mais uma tentativa se ocorrer um tempo limite.
- Os favoritos são salvos para uso offline. Para não sobrecarregar o museu, as imagens são baixadas uma por vez, com uma pausa de `PREFETCH_PAUSE` segundos; cada imagem é solicitada apenas uma vez. Se o museu recusar um tamanho de imagem (`400`, `403`, `404`), ele não será solicitado novamente por 30 dias. Os arquivos dos favoritos nunca são removidos para liberar espaço.
- Sempre que usa a API, o aplicativo solicita apenas os campos necessários e respeita o limite de uma solicitação por segundo.

## A cópia instantânea do catálogo

O museu publica um dump dos seus dados todas as noites:
<https://artic-api-data.s3.amazonaws.com/artic-api-data.tar.bz2>. A documentação está em <https://github.com/art-institute-of-chicago/api-data>.

O script `tools/build_snapshot.py` transforma o dump em dois arquivos: `manifest.json` e um arquivo de dados cujo nome é derivado do seu conteúdo (`catalog-<hash>.jsonl.gz`). Ele é um arquivo JSON Lines compactado com gzip, com uma obra por linha e na ordem da lista fornecida pela própria API. O workflow `.github/workflows/snapshot.yml` executa o processo toda segunda-feira e publica os arquivos como assets do release marcado com a tag `catalog-snapshot`. O aplicativo usa `data.SNAPSHOT_URL`, que deve apontar para o repositório que hospeda os arquivos. Um endereço incorreto apenas faz com que o aplicativo use a alternativa descrita acima.

Para gerar uma cópia manualmente:

~~~sh
curl -O https://artic-api-data.s3.amazonaws.com/artic-api-data.tar.bz2
python3 tools/build_snapshot.py artic-api-data.tar.bz2 out/     # cerca de 10 s; recusa dumps com menos de 50.000 obras
~~~

A publicação substitui o manifesto enquanto alguns aplicativos ainda podem estar lendo o manifesto anterior. Um aplicativo que já leu o manifesto antigo ainda precisa acessar o arquivo de dados correspondente. Por isso, o workflow não exclui imediatamente o arquivo antigo. O script `tools/prune_snapshot_assets.py` mantém o arquivo indicado pelo novo manifesto, aquele indicado pelo manifesto substituído (que será removido na execução seguinte, uma semana depois) e qualquer arquivo com menos de três dias. Se não for possível ler o manifesto substituído, nada é excluído.

Há um intervalo que não pode ser eliminado no servidor: o GitHub não consegue substituir um asset em uma única etapa, então o arquivo `manifest.json` fica ausente por um ou dois segundos durante o envio (segunda-feira, 04:17 UTC). O aplicativo lida com isso: uma resposta “não encontrado” do servidor de snapshots é tentada novamente 10 segundos depois (`SNAPSHOT_NOT_FOUND_RETRIES`). Essa tentativa lê o manifesto outra vez e também encontra o novo arquivo de dados, caso o antigo tenha sido excluído nesse meio-tempo. Durante esse intervalo, a linha de status continua informando que a coleção está sendo baixada. Só depois de duas respostas “não encontrado” o aplicativo usa a API do museu: um snapshot ainda não publicado apenas causa essa breve espera, sem exibir um erro. Outras recusas (`400`, `401`, `403`, `410`) são consideradas definitivas imediatamente; o mesmo vale para uma resposta `404` da própria API. Versões do aplicativo anteriores a essa alteração desistem já na primeira resposta `404`.

Uma cópia que não pode ser lida deixa cada novo usuário apenas com as obras incluídas no aplicativo. Por isso, `tools/check_snapshot_url.py` lê a cópia publicada usando o próprio código do aplicativo, a partir do endereço incorporado nele, e verifica se esse endereço corresponde ao local para onde o repositório publica os arquivos. O script é executado ao final do workflow de publicação do snapshot e também pelo workflow `.github/workflows/snapshot-url.yml`, quando `data.py` muda e uma vez por semana. Para executá-lo manualmente:

~~~sh
python3 tools/check_snapshot_url.py --repository owner/name
~~~

O aplicativo não confia cegamente nos dados baixados (`src/artwaita/snapshot.py`): o manifesto precisa ter uma estrutura válida e só pode indicar um arquivo na própria pasta; o tamanho do download é limitado e o conteúdo precisa corresponder ao SHA-256. Cada registro é validado campo por campo (um registro inválido é ignorado, e um ID de imagem que possa alterar o endereço da imagem é recusado; a mesma regra vale para as respostas da API e para o cache de imagens). As obras ausentes do snapshot nunca são excluídas apenas com base nele: o museu precisa confirmar a retirada. Somente endereços `http` e `https` são usados. Os dados pertencem ao museu (os metadados são disponibilizados sob CC0); as imagens continuam sendo obtidas, como antes, do servidor de imagens do museu.

## Vários museus (em desenvolvimento)

O arquivo `src/artwaita/sources.py` descreve os museus: `id = (museum << 48) | número_do_próprio_museu`, com `aic=0`, `cma=1`, `met=2` e `rijks=3` (os IDs do AIC permanecem inalterados). Ele também define os endereços das páginas das obras e das imagens.

Um museu com suporte a IIIF (AIC, Rijksmuseum) fornece imagens em qualquer largura. Cleveland e The Met têm dois arquivos por obra, armazenados em cache nas larguras de 843 e 3.200 px. O campo `image_path` contém as partes necessárias para montar os endereços: `<accession>/<accession>` para Cleveland e `<department>/<file>` para The Met. Os IDs de imagem que não pertencem ao AIC começam com a chave do museu.

A configuração `museums` determina quais museus estão ativados (inicialmente, apenas o AIC). As Preferências só oferecem outro museu depois que seu snapshot é publicado ou suas obras já estão no dispositivo; assim, não é necessário lançar uma nova versão do aplicativo para ativá-lo. Desativar um museu oculta suas obras e interrompe o download, mas preserva os dados e os favoritos. O AIC é sincronizado por `sync.py`; os demais museus usam apenas snapshots (`museumsync.py`). Esse processo verifica cada museu novamente após 14 dias, baixa os dados somente quando o manifesto aponta para novos dados e remove as obras que não aparecem mais no snapshot (nunca os favoritos, e não remove nada se mais da metade da coleção desapareceria).

Até que o workflow dos outros museus seja executado, somente o snapshot do AIC é publicado.

Os geradores estão em `tools/sources/` e são executados por `.github/workflows/snapshot.yml`:

- `aic.py` transforma o dump noturno do museu em um snapshot (o nome antigo é `tools/build_snapshot.py`);
- `cma.py` lê a lista completa de obras CC0 do Cleveland Museum of Art pela API, em algumas dezenas de solicitações;
- `met.py` consulta cada objeto individualmente, e `rijks.py` coleta dados por OAI-PMH (EDM), 50 registros por solicitação. Ambos param após `--minutes`, salvam o progresso em um arquivo de estado (um asset `state-<museum>.jsonl.gz` do release) e continuam na próxima execução. O snapshot só é escrito quando a primeira varredura termina; as varreduras seguintes buscam apenas as alterações, no máximo a cada `--every` dias.

Nenhum gerador publica um snapshot com menos de 90% das obras do snapshot publicado anteriormente, nem um arquivo grande demais para o aplicativo. Os geradores foram escritos com base na documentação dos museus e testados com respostas simuladas; **ainda não foram executados contra os servidores dos museus**. Portanto, confira o log da primeira execução de cada um.

Cada museu tem seus próprios arquivos no release `catalog-snapshot`: `manifest.json` (AIC), `manifest-cma.json`, `manifest-met.json` e `manifest-rijks.json`. O manifesto do AIC permanece no **formato 1**, compatível com as versões já lançadas do aplicativo; os demais usam o formato 2, que identifica o museu no cabeçalho.

## O arquivo do catálogo e sua versão

O catálogo (`src/artwaita/catalog.py`) é um banco de dados SQLite que conhece sua própria versão (`PRAGMA user_version`). Na inicialização, o aplicativo lê esse número e, somente se a versão estiver desatualizada, atualiza o arquivo em uma única transação que mantém o bloqueio de escrita. Se uma segunda instância do aplicativo iniciar ao mesmo tempo, ela aguarda e depois encontra a atualização concluída. Se uma etapa falhar, a transação é revertida e o arquivo permanece exatamente como estava. Uma inicialização normal apenas lê o banco de dados.

- **Para alterar uma tabela**, adicione uma função ao final de `_MIGRATIONS` (ela transforma a versão N em N + 1) e incremente `SCHEMA_VERSION`. Um teste falha até que os dois valores correspondam. Nunca edite uma etapa que já tenha sido lançada.
- **Um arquivo criado por uma versão mais recente do aplicativo** é recusado (`SchemaTooNewError`) e permanece intacto; nunca é colocado de lado como se estivesse danificado.
- **`search_text`** (a cópia normalizada do título, artista e outros campos) não precisa de uma etapa própria. O arquivo guarda uma impressão digital do resultado de `fold()` e `Artwork.search_text` para uma amostra fixa. Se o código passar a produzir outro resultado, a coluna será recriada a partir das demais. Isso leva cerca de um segundo para 130.000 obras e acontece uma única vez.

## Pesquisa por descrição

Digite o que deseja ver (*red flowers on a Japanese print*, *спокойное море и лодка*) e as obras correspondentes aparecerão primeiro. A pesquisa funciona em qualquer idioma: as palavras da consulta encontram algumas obras, e um modelo que compreende o significado do texto encontra outras.

O recurso fica **desativado até que o usuário o ative**. Um banner abaixo do campo de pesquisa oferece a ativação e informa o tamanho do download. A mesma opção está disponível nas Preferências, onde também é possível remover o modelo. Tudo é executado no próprio dispositivo e funciona sem internet depois de configurado; não há nenhum servidor nosso envolvido.

- **O modelo** é a parte textual do EmbeddingGemma 2 (Apache-2.0, int8, exportação ONNX da comunidade), com 346 MB: três arquivos de uma revisão fixa no Hugging Face (`embedding.MODEL`), cada um verificado por tamanho e SHA-256 antes do uso, baixados para `~/.local/share/artwaita/models/` com suporte à retomada. O modelo é carregado quando uma pesquisa precisa dele e liberado após dois minutos.
- **Criação do índice.** Depois do download, cada obra recebe um vetor de 256 números (int8, 260 bytes; cerca de 34 MB para 130.000 obras), calculado a partir do título, da descrição da imagem fornecida pelo museu, do artista, do material, do estilo e da origem. O processo ocorre em segundo plano. A opção *Preparar mais rápido*, nas Preferências, elimina as pausas e utiliza mais processadores. São processadas 16 obras por vez, em uma única thread de trabalho, com duas threads do ONNX Runtime e pausas proporcionais ao tempo de processamento (`semantic.DUTY`; durante o download da coleção, a pausa é triplicada por `BUSY_SLOWDOWN`). O processo não ocorre enquanto o sistema está economizando energia. Somente texto é lido do catálogo: nenhuma imagem é baixada e nenhuma solicitação é feita ao museu. A pesquisa funciona com o que já estiver pronto. Os vetores ficam no banco de dados do catálogo (tabela `embeddings`, versão 2 do esquema); uma obra nova ou alterada recebe seu vetor automaticamente, uma obra retirada perde o vetor por meio de um trigger e os vetores criados por outro modelo são descartados.
- **Pesquisa.** A consulta é enviada ao modelo no formato para o qual ele foi treinado (`task: search result | query: …`). Os vetores da consulta são comparados aos vetores das obras (`vectorindex.rank`). Obras que contêm todas as palavras da consulta recebem uma pontuação extra, para que uma correspondência exata possa superar uma aproximação semântica. Assim que os melhores resultados por significado ficam prontos, eles substituem os resultados encontrados pelas palavras. `SEMANTIC_TOP`, `HIT_LIMIT`, `KEYWORD_BONUS`, `RELEVANCE_CUT` e `MIN_BY_MEANING` são valores iniciais, ainda não ajustados.
- **Pacotes.** São necessários `numpy`, `onnxruntime` e `tokenizers` (`requirements-semantic.txt`). Uma compilação sem esses pacotes não exibe o banner; as Preferências ainda mostram o grupo desativado, com uma mensagem informando que o recurso não está disponível nessa compilação. Um Flatpak criado a partir de um arquivo oficial de release precisa incluir esses pacotes no próprio arquivo, compilados para cada arquitetura.
- **Conexão com franquia de dados.** O clique do usuário no banner é considerado consentimento para o download (o tamanho aparece no botão). Um download iniciado em uma sessão anterior aguarda uma conexão sem limite, assim como acontece com a coleção.

**Antes de uma versão ser lançada**, execute as duas ferramentas. Os testes usam um modelo simulado com as mesmas entradas, saídas e estrutura de arquivos do modelo real, portanto verificam o código ao redor dele; os pesos reais ainda não foram executados no ambiente de desenvolvimento.

~~~bash
python3 tools/pin_model.py          # compara os tamanhos e hashes em embedding.py com os arquivos no Hugging Face
python3 tools/semantic_check.py     # carrega o modelo real: verifica a classificação em inglês e russo e o tempo por obra
~~~

Até que `semantic_check.py` seja executado em uma máquina real, ainda não se conhecem a velocidade da indexação (a ferramenta informa o tempo para toda a coleção), a capacidade do modelo de encontrar pinturas em vez de frases curtas e se o grafo tem exatamente as entradas e a saída descritas no cartão do modelo. Se não tiver, o código informa o problema em vez de retornar resultados incorretos.

## Idiomas

As traduções da interface são módulos Python simples em `src/artwaita/locales/` (sem etapa de compilação). Para adicionar um idioma, copie `pt_BR.py`, traduza-o e adicione o código e o nome do idioma em sua própria língua a `LANGUAGES`, em `src/artwaita/i18n.py`. O arquivo é detectado automaticamente durante a instalação. Um teste verifica se não há traduções faltando nem entradas extras.

Os títulos, nomes dos artistas e descrições das obras vêm do museu em inglês.

### Nomes de estilos, lugares e materiais

Esses nomes não são mensagens da interface: são milhares de termos, e o museu continua acrescentando novos. Eles ficam em `src/artwaita/glossaries/<code>.py`, em módulos simples de tabelas, um por idioma (veja `glossary.py`). A tradução aparece apenas onde é exibida ao usuário. O catálogo, o filtro de estilos e o banco de dados mantêm os nomes originais em inglês do museu, para que nada mais dependa do idioma. Uma pesquisa feita em um idioma que tenha glossário também encontra os termos traduzidos.

- Cada valor é traduzido por inteiro ou não é traduzido: quando um termo não está no glossário, é exibido como o museu o escreveu. Assim, o glossário pode começar pequeno. Cada linha traduzida mantém a formulação do museu em uma dica de ferramenta.
- Para adicionar um idioma, copie `glossaries/ru.py` e traduza-o. Não é preciso configurá-lo em outro lugar: o módulo é encontrado pelo nome (`pt_BR` usa `pt` como alternativa), e o `meson` instala a pasta inteira.
- `tools/glossary_coverage.py ru` lista os termos que ainda faltam, começando pelos mais frequentes, para que o trabalho possa priorizar o que é mais importante.
- Outro museu que publique em inglês não precisa de nada disso. Um museu que publique em outro idioma precisa de seus próprios glossários; mantenha-os separados destes.

## Instalação com um único passo

Abra um terminal, **arraste o arquivo `build.sh` para a janela do terminal** e pressione Enter.

O script compila o Flatpak e o instala para o seu usuário. Depois, inicie o aplicativo pela grade de aplicativos ou com:

~~~sh
flatpak run io.github.tamikhui.Artwaita
~~~

Outros comandos:

~~~sh
./build.sh run        # compilar, instalar e iniciar
./build.sh test       # somente os testes
./build.sh check      # testes, depois compilação e instalação
./build.sh dev        # iniciar a partir da árvore de fontes, sem compilação (requer GTK 4 + libadwaita)
./build.sh meson      # compilação Meson convencional em ./build/install
./build.sh clean      # remover os diretórios de compilação
~~~

Requisitos: `flatpak` e `flatpak-builder`. No Fedora Silverblue, instale com `rpm-ostree install flatpak-builder` ou `flatpak install flathub org.flatpak.Builder` — o script aceita qualquer uma das opções.

Se o runtime e o SDK do GNOME 51 não estiverem instalados, eles serão baixados automaticamente do Flathub. Se a compilação falhar por causa do `rofiles-fuse`, o script tenta novamente sem ele.

## Executar a partir da árvore de fontes

~~~sh
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1   # Debian/Ubuntu; libadwaita >= 1.5 (a versão 1.6 adiciona o indicador nativo de carregamento; a 1.8, o diálogo de atalhos de teclado; versões anteriores usam alternativas)
PYTHONPATH=src python3 -m artwaita
~~~

## Compilar e instalar com Meson

~~~sh
meson setup build --prefix="$PWD/build/install"
meson install -C build
build/install/bin/artwaita
meson test -C build
~~~

## Compilar o Flatpak manualmente

~~~sh
flatpak install flathub org.gnome.Platform//51 org.gnome.Sdk//51
flatpak-builder --user --install --force-clean build-dir io.github.tamikhui.Artwaita.json
flatpak run io.github.tamikhui.Artwaita
~~~

Você também pode abrir `io.github.tamikhui.Artwaita.json` no GNOME Builder.

O manifesto instala `numpy`, `onnxruntime` e `tokenizers` (`requirements-semantic.txt`) com `pip` durante a compilação, para que o recurso de pesquisa por descrição esteja disponível. Isso exige conexão com a internet durante a compilação e é destinado a compilações locais. Para uma compilação do Flathub, os pacotes precisam ser listados como fontes com checksums, por exemplo usando `flatpak-pip-generator`.

## Testes

~~~sh
python3 -m unittest tests.test_core                 # banco de dados e versões, mapeamento da API, idiomas, configurações, favoritos
python3 -m unittest tests.test_sync                 # download de dados usando uma API de museu simulada
python3 -m unittest tests.test_snapshot             # arquivos de snapshot e ferramentas de compilação e publicação
python3 -m unittest tests.test_modelstore           # download do modelo de pesquisa: retomada, checksums, espaço em disco
python3 -m unittest tests.test_semantic             # textos, modelo (simulado), vetores, classificação
python3 -m unittest tests.test_semantic_service     # serviço: estados, indexação, pesquisa, erros
python3 -m unittest tests.test_builders             # geradores de snapshots dos museus, com respostas simuladas
xvfb-run -a python3 tests/test_ui.py                # janela real em um display virtual
~~~

Os testes usam servidores locais e pastas temporárias, portanto não precisam de internet e nunca tocam nos seus dados. Os três testes de pesquisa por descrição precisam de `numpy`, `onnxruntime` e `tokenizers`; os testes que não podem ser executados sem esses pacotes são ignorados.

## Publicação de versões

1. Defina a versão em `meson.build` e adicione um elemento `<release>` com a versão e a data ao arquivo metainfo. Coloque `gallery.png`, `favorites.png` e `preferences.png` em `data/screenshots/`.
2. Envie uma tag `vX.Y.Z`. O workflow `.github/workflows/release.yml` compila os arquivos `artwaita-X.Y.Z-linux-<arch>.tar.gz` para x86_64 e aarch64 dentro do SDK do GNOME 51 (`packaging/build-release.sh`), verifica se eles podem ser importados no runtime do GNOME 51 e publica um release no GitHub.
3. O release também inclui `flatpark-package.tar.gz`: o diretório a ser adicionado ao [FlatPark](https://flatpark.org/docs/packagers/submitting/) em `registry/`, com checksums e tamanhos preenchidos. Os arquivos de origem ficam em `packaging/flatpark/`. Compile, instale e use o pacote antes de abrir o pull request (`packaging/FLATPARK_PR.md` contém um texto inicial).

O arquivo é feito para um único local, `/app/extra/artwaita`; não é um download genérico para Linux. No pull request do FlatPark, adicione uma linha para o aplicativo em `docs` → *Upstream approvals* (exigido por `upstream_approved: true`).

## Dados

Os metadados (CC0) vêm da API do Art Institute of Chicago; as imagens são carregadas sob demanda pelo serviço IIIF do museu (`https://www.artic.edu/iiif/2`). As imagens de obras em domínio público são CC0; as demais imagens ainda podem estar protegidas por direitos autorais.

A variável `ARTWAITA_API_BASE` direciona o aplicativo para outro servidor de API (para desenvolvimento).
