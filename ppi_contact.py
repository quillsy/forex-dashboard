"""Public project contact, independent of price ingestion and cached rendering modules."""


def render_contact(ui):
    """Provide an account-independent contact route without exposing visitor inputs."""
    from shared_snapshot import PROJECT_API
    ui.title("FX Dashboard · FXMacroResearch/1.0")
    ui.markdown(
        "The **FX Dashboard project** operates this collector. It checks UK producer "
        "output prices and the national core measure for a free macroeconomic dashboard. "
        "It checks the ONS bulletin and downloads one workbook per monthly release. "
        "The dashboard serves stored rates. Viewing it never triggers a PPI download."
    )
    ui.subheader("Contact the project")
    ui.markdown(
        f"Open the [public GitHub project record]({PROJECT_API}). "
        "Find the **html_url** ending in **/forex-dashboard** and open that address. "
        "Choose **Issues** and then **New issue**. Use **FXMacroResearch** in the title "
        "for requests about access, attribution or rate limits."
    )
    ui.caption("GitHub sign-in is required to post. Issues are public. "
               "Please omit personal information, credentials and request logs.")
