(() => {
  const canvas = document.getElementById('booking-location-map');
  if (!canvas) return;
  const status = document.getElementById('booking-map-status');
  if (!window.L) {
    status.textContent = 'The map is unavailable. Open a location from the list below.';
    return;
  }

  const points = JSON.parse(document.getElementById('booking-location-points').textContent);
  canvas.hidden = false;
  status.hidden = true;
  const map = L.map(canvas, {scrollWheelZoom: false});
  fetch(canvas.dataset.basemap)
    .then(response => {
      if (!response.ok) throw new Error('Basemap unavailable');
      return response.json();
    })
    .then(data => {
      L.geoJSON(data, {interactive: false, style: {
        color: '#738c83', weight: 1, fillColor: '#c0d2b4', fillOpacity: 1,
      }}).addTo(map);
      map.attributionControl.addAttribution('Made with Natural Earth');
    })
    .catch(() => {
      status.hidden = false;
      status.textContent = 'The basemap could not load. Saved location pins are still available.';
    });

  const bounds = [];
  for (const point of points) {
    const position = [point.lat, point.lng];
    bounds.push(position);
    const link = document.createElement('a');
    link.href = point.url;
    link.className = 'booking-map-pin';
    link.setAttribute('aria-label', point.name);
    const tip = document.createElement('span');
    tip.textContent = point.name;
    const marker = L.marker(position, {
      keyboard: false,
      icon: L.divIcon({className: 'booking-map-marker', html: link, iconSize: [24, 24], iconAnchor: [12, 24]}),
    }).addTo(map);
    marker.bindTooltip(tip);
    link.addEventListener('focus', () => marker.openTooltip());
    link.addEventListener('blur', () => marker.closeTooltip());
  }
  map.fitBounds(bounds, {padding: [42, 42], maxZoom: 8});
})();
