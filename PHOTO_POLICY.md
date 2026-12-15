# Featured images

New drafts use the first approved candidate that passes the checks. The search order is the reviewed photo list, Pexels when PEXELS_API_KEY is set, then Wikimedia Commons (CC0 or public domain metadata with no listed restrictions or attribution requirement). The AI illustration fallback gets two attempts. Rejected images never enter the post body. The legacy repair command remains separate.

For a cleared press or company photograph add a record to approved_photos.json with provider, match (specific headline phrase), page (rights or source page), url (trusted direct HTTPS image), label, credit and license. Allowed licenses are CC0, Public domain or Approved editorial use. Confirm permission for automated reuse, resizing and any credit requirements before adding a record. Use only assets that do not require visible article credits. Never include temporary tokens. The list starts empty.

The workflow saves image fingerprints, source details, alt text and media IDs in state/seen.json from deployment onward. A visual model screens candidates including fallback illustrations. Review the GitHub notes and WordPress preview before publishing. Automated checks can miss rights issues, visual similarities and watermarks.

Run Check editorial photography manually for a real photo test without WordPress access. Run python -m unittest test_photography locally for offline checks.
