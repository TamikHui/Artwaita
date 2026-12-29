conf = configuration_data()
conf.set('PYTHON', py_installation.full_path())
conf.set('VERSION', meson.project_version())
conf.set('APP_ID', app_id)
conf.set('pkgdatadir', pkgdatadir)

configure_file(
  input: 'artwaita.in',
  output: 'artwaita',
  configuration: conf,
  install: true,
  install_dir: get_option('bindir'),
  install_mode: 'r-xr-xr-x',
)

configure_file(
  input: 'artwaita/config.py.in',
  output: 'config.py',
  configuration: conf,
  install: true,
  install_dir: moduledir,
)

install_data(
  'artwaita/__init__.py',
  'artwaita/__main__.py',
  'artwaita/catalog.py',
  'artwaita/data.py',
  'artwaita/detail.py',
  'artwaita/favorites.py',
  'artwaita/glossary.py',
  'artwaita/i18n.py',
  'artwaita/images.py',
  'artwaita/main.py',
  'artwaita/model.py',
  'artwaita/museums.py',
  'artwaita/museumsync.py',
  'artwaita/net.py',
  'artwaita/offline.py',
  'artwaita/vectorindex.py',
  'artwaita/semantic.py',
  'artwaita/modelstore.py',
  'artwaita/embedding.py',
  'artwaita/preferences.py',
  'artwaita/screen.py',
  'artwaita/settings.py',
  'artwaita/snapshot.py',
  'artwaita/sources.py',
  'artwaita/sync.py',
  'artwaita/viewer.py',
  'artwaita/widgets.py',
  'artwaita/workers.py',
  'artwaita/window.py',
  install_dir: moduledir,
)

# Every language, of the messages and of the glossaries, present and future: no list to keep up to date. (A
# language file that was left out of a list would be missing from the installed app, and only when someone chose
# that language.)
install_subdir('artwaita/locales', install_dir: moduledir, exclude_directories: ['__pycache__'])
install_subdir('artwaita/glossaries', install_dir: moduledir, exclude_directories: ['__pycache__'])

test('Unit tests', py_installation,
  args: ['-m', 'unittest', 'discover', '-s', meson.project_source_root() / 'tests', '-p', 'test_core.py'],
  env: {'PYTHONPATH': meson.project_source_root() / 'src'},
)

test('Download of the collection', py_installation,
  args: ['-m', 'unittest', 'discover', '-s', meson.project_source_root() / 'tests', '-p', 'test_sync.py'],
  env: {'PYTHONPATH': meson.project_source_root() / 'src'},
)

test('Snapshot of the collection', py_installation,
  args: ['-m', 'unittest', 'discover', '-s', meson.project_source_root() / 'tests', '-p', 'test_snapshot.py'],
  env: {'PYTHONPATH': meson.project_source_root() / 'src'},
)

test('Search model: download and storage', py_installation,
  args: ['-m', 'unittest', 'discover', '-s', meson.project_source_root() / 'tests', '-p', 'test_modelstore.py'],
  env: {'PYTHONPATH': meson.project_source_root() / 'src'},
)

# The two tests of search by description skip themselves when numpy, onnxruntime, tokenizers or onnx are missing.
test('Search by description: texts, model, vectors', py_installation,
  args: ['-m', 'unittest', 'discover', '-s', meson.project_source_root() / 'tests', '-p', 'test_semantic.py'],
  env: {'PYTHONPATH': meson.project_source_root() / 'src'},
)

test('Search by description: the service', py_installation,
  args: ['-m', 'unittest', 'discover', '-s', meson.project_source_root() / 'tests', '-p', 'test_semantic_service.py'],
  env: {'PYTHONPATH': meson.project_source_root() / 'src'},
)
