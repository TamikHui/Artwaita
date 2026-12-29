project('artwaita',
  version: '1.0.0',
  meson_version: '>= 0.62.0',
  license: 'MIT',
)

python = import('python')
py_installation = python.find_installation('python3')

app_id = 'io.github.tamikhui.Artwaita'
pkgdatadir = get_option('prefix') / get_option('datadir') / meson.project_name()
moduledir = pkgdatadir / 'artwaita'

subdir('data')
subdir('src')
