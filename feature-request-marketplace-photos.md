**Subject: Feature request: all listing photos from the Facebook connector's Marketplace commands**

Hi Muse team,

I use Muse's Facebook connector to search Marketplace, both in chat and from a small personal script that runs through an event hook. It works well, with one gap: photos.

**What happens now**
`facebook-cli marketplace search` and `marketplace listing details` return a single photo per listing: `image_url`, a 403×403 thumbnail of the main photo. Nothing else about photos comes back, either on stdout or in the `--out` file: no other photos, no photo count, no larger sizes. For example, a listing can have several photos, but `listing details` (by `--listing-id` or `--url`) returns only that one thumbnail.

**What I'd like**
When I open the same listing in the Muse app, the side panel shows the full gallery, so the data is already available to Muse. I'd like the Marketplace commands to return it as well. For example:

- `listing details` returns a `photos` list (every photo, in the seller's order) in its `--out` file, with a larger size than 403×403 if possible, or
- an option such as `listing details --photos all`, so the extra data is only fetched when asked for.

Signed links that expire are fine; I download what I need straight away.

**Why it matters**
For used items, one thumbnail usually isn't enough to judge condition: damage, wear and missing parts tend to show up in the 2nd–6th photos. At the moment I have to open every listing in the app to see them, which defeats the point of searching through Muse.

What I've already tried, all read-only through Muse's own tools: `listing details` by ID and by URL, the `--help` text of every Marketplace command, `shopping product-details` (it returns 404 for Marketplace listing IDs), and catalog search with `--seller-type secondhand` (it returns Depop and eBay items, not Marketplace). None of these returns more than one Marketplace photo.

Thanks for considering it.
