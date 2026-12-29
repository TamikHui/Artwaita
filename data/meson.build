install_data('artworks.json', 'style.css', install_dir: pkgdatadir)

install_data('@0@.desktop'.format(app_id),
  install_dir: get_option('datadir') / 'applications')
install_data('@0@.metainfo.xml'.format(app_id),
  install_dir: get_option('datadir') / 'metainfo')

foreach size : ['32x32', '48x48', '64x64', '128x128', '256x256', '512x512']
  install_data('icons/hicolor/@0@/apps/@1@.png'.format(size, app_id),
    install_dir: get_option('datadir') / 'icons/hicolor' / size / 'apps')
endforeach
install_data('icons/hicolor/symbolic/apps/@0@-symbolic.svg'.format(app_id),
  install_dir: get_option('datadir') / 'icons/hicolor/symbolic/apps')

desktop_file_validate = find_program('desktop-file-validate', required: false)
if desktop_file_validate.found()
  test('Validate desktop file', desktop_file_validate,
    args: [files('@0@.desktop'.format(app_id))])
endif

appstreamcli = find_program('appstreamcli', required: false)
if appstreamcli.found() and get_option('validate_metainfo')
  test('Validate metainfo', appstreamcli,
    args: ['validate', '--no-net', '--explain', files('@0@.metainfo.xml'.format(app_id))])
endif
