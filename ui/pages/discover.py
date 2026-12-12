"""Discover events and places: filters, list cards, optional map."""
import math
from datetime import timedelta

import pandas as pd
import pydeck as pdk
import streamlit as st

from event_finder.fixtures import BOROUGHS, INTERESTS
from ui import common as c

EVENT_COLOR = [234, 88, 12, 210]   # orange
PLACE_COLOR = [37, 99, 235, 210]   # blue
MAP_HEIGHT = 480


def fit_view(points, height, width=1000):
    """Centre on the points' bounding box and pick the largest Web-Mercator zoom that still shows them all.

    At zoom z deck.gl draws the world 512 * 2**z px wide, so a span of d degrees of longitude takes
    512 * 2**z * d / 360 px; latitude is stretched by 1/cos(lat). One point (or a tight cluster) gets street zoom.
    """
    lat_min, lat_max = float(points.lat.min()), float(points.lat.max())
    lon_min, lon_max = float(points.lon.min()), float(points.lon.max())
    lat, lon = (lat_min + lat_max) / 2, (lon_min + lon_max) / 2
    lon_span = max(lon_max - lon_min, 1e-4)
    lat_span = max(lat_max - lat_min, 1e-4) / max(math.cos(math.radians(lat)), 0.1)
    zoom = min(math.log2(width * 360 / (512 * lon_span)), math.log2(height * 360 / (512 * lat_span))) - 0.4
    return pdk.ViewState(latitude=lat, longitude=lon, zoom=round(max(3.0, min(zoom, 14.0)), 2), pitch=0)


c.header("Discover", "Upcoming events sort by soonest start; places rank by your interests.")
me = c.store().profile(c.actor())
f1, f2, f3, f4 = st.columns(4)
boroughs = f1.multiselect("Borough", BOROUGHS, default=[b for b in me["boroughs"] if b in BOROUGHS])
activities = f2.multiselect("Activity", INTERESTS)
kind = f3.selectbox("Type", ["Any", "Event", "Place"])
price_choice = f4.selectbox("Max price", ["Any", "Free", "$10", "$20", "$50"])
max_price = None if price_choice == "Any" else 0 if price_choice == "Free" else int(price_choice[1:])
limit_dates = st.checkbox("Limit event dates")
start = end = None
if limit_dates:
    today = c.local(c.store().clock()).date()
    picked = st.date_input("Event dates", value=(today, today + timedelta(days=7)), min_value=today)
    if isinstance(picked, (tuple, list)) and picked:
        start, end = picked[0], picked[-1]
rows = c.store().search(boroughs=boroughs, activities=activities, max_price=max_price,
                        kind=None if kind == "Any" else kind, start=start, end=end, interests=me["interests"])
if max_price is not None:
    st.caption("Listings with unknown prices are hidden while a price filter is active.")
favorites = c.store().favorites(c.actor())
list_tab, map_tab = st.tabs([f"List ({len(rows)})", "Map"])
with list_tab:
    if not rows:
        st.info("No listings match. Try another borough, activity or price.")
    for item in rows:
        c.listing_card(item, "disc", favorites)
with map_tab:
    points = pd.DataFrame([{"title": r["title"], "lat": float(r["lat"]), "lon": float(r["lon"]), "kind": r["kind"],
                            "activity": r.get("activity", ""), "price": c.price_label(r.get("price")),
                            "when": c.fmt_time(r.get("starts")) if r.get("starts") else "Open hours",
                            "color": EVENT_COLOR if r["kind"] == "Event" else PLACE_COLOR}
                           for r in rows if r.get("lat") is not None and r.get("lon") is not None])
    if points.empty:
        st.info("Nothing to map. The list works without a map or precise location.")
    else:
        missing = len(rows) - len(points)
        st.caption(":orange[●] Events  ·  :blue[●] Places  ·  hover a dot for title, price and type"
                   + (f"  ·  {missing} listing(s) without a location are only in the list" if missing else ""))
        layer = pdk.Layer("ScatterplotLayer", points, get_position="[lon, lat]", get_fill_color="color",
                          get_radius=120, radius_min_pixels=6, radius_max_pixels=14, stroked=True,
                          get_line_color=[255, 255, 255], line_width_min_pixels=1, pickable=True)
        st.pydeck_chart(pdk.Deck(layers=[layer], initial_view_state=fit_view(points, MAP_HEIGHT), map_style=None,
                                 tooltip={"html": "<b>{title}</b><br/>{kind} · {activity}<br/>{price}<br/>{when}",
                                          "style": {"fontSize": "13px"}}),
                        height=MAP_HEIGHT)
