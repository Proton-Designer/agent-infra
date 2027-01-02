"""Item 11: forty made-up notes that are held back, and ten corrections on OTHER notes. A note's right answer is a choice the owner
made and nobody could guess from the teams' sentences alone; each kind has one correction. Nothing here is real."""

WHO = (
    ("team:web", "Web", "builds and fixes the website"),
    ("team:docs", "Docs", "writes guides and leaflets"),
    ("team:ops", "Ops", "keeps the servers running"),
    ("agent:figures", "figures", "keeps the numbers"),
    ("me", "You", "what only Ayman can do in person"),
)

# kind: (who it is for, the correction: a note of that kind that is NOT among the forty, and the forty's four of it)
CASES: dict[str, tuple[str, str, tuple[str, str, str, str]]] = {
    "newsletter": ("team:docs", "Put together the monthly newsletter for March", (
        "The newsletter for April is due", "Newsletter: add the opening hours", "Draft next week's newsletter", "Shorten the newsletter intro")),
    "prices": ("agent:figures", "Update the price list with the new delivery fee", (
        "The price list needs the winter prices", "Raise the prices on the list by two percent", "Check the price of the large box", "Add the gift card to the price list")),
    "screenshots": ("team:docs", "Retake the screenshots of the booking steps", (
        "Screenshots of the account page are old", "New screenshots for the setup steps", "The screenshots show the old logo", "Crop the screenshots of the cart")),
    "forms": ("team:ops", "The sign-up form sends no mail, look at it", (
        "The contact form sends nothing", "The order form mail arrives twice", "The booking form mail goes to spam", "The feedback form never sends its mail")),
    "suppliers": ("me", "Ring the supplier about the late pallets", (
        "Talk to the supplier about the minimum order", "The supplier wants a new contract", "Ask the supplier for a discount", "Meet the supplier on the new terms")),
    "backups": ("team:ops", "Check that last night's backup restores", (
        "The backup job took too long", "Move the backup to the second disk", "Backup report shows a warning", "Keep the backup for ninety days")),
    "errorpages": ("team:web", "The error page for a missing product looks broken", (
        "The error page shows no menu", "Make the error page friendlier", "The error page has the wrong colours", "The error page links nowhere")),
    "invoices": ("agent:figures", "Send the open invoices list for February", (
        "Which invoices are still open", "An invoice was paid twice, find it", "Total the invoices of last quarter", "Number the invoices from one again")),
    "photos": ("team:web", "Swap the front page photo for the spring one", (
        "The team photo on the page is old", "Add the photo of the new shop", "Product photo is sideways", "Compress the big photo on the about page")),
    "leaflet": ("team:docs", "Leaflet for the summer fair, one side", (
        "Leaflet for the open day", "Reprint the leaflet with the new address", "A leaflet in large type", "Fold the leaflet in three")),
}  # fmt: skip
