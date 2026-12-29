# FlatPark pull request

Branch: `add/io.github.tamikhui.Artwaita`

Title: `feat(artwaita): add Artwaita, a gallery of museum art collections (io.github.tamikhui.Artwaita)`

## Body

**What:** Artwaita (`io.github.tamikhui.Artwaita`), a GTK 4 / libadwaita gallery. I am its developer.

**Packaging:** the release archives from this app's GitHub releases (x86_64, aarch64) as extra-data, on
org.gnome.Platform 51. The archive carries numpy, onnxruntime and tokenizers for search by description.

**Sandbox:** network (museum APIs, pictures, the catalog snapshot, the optional model), Wayland with X11 fallback,
IPC, DRI. No filesystem access: saving goes through the file portal.

**Tested:** (tick only what you did)

- [ ] built and installed with `./scripts/publish.sh --verify io.github.tamikhui.Artwaita`
- [ ] `./scripts/check-apply-extra.sh io.github.tamikhui.Artwaita`
- [ ] started; the collection downloads and pictures show
- [ ] search, favorites, saving a picture
- [ ] search by description (model download and a query)
- [ ] settings and favorites survive a restart
- aarch64: built by CI, not run

**Flathub:** not there. **Prior requests:** none.

## Row for docs → Upstream approvals (same pull request; fill in the PR number and date)

| Artwaita | `io.github.tamikhui.Artwaita` | Approved by construction — submitted and maintained by its own developer ([flatpark#NNNN](https://github.com/flatpark/flatpark/pull/NNNN)) | YYYY-MM-DD |
