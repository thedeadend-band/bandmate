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
  const imagery = L.tileLayer(
    'https://basemap.nationalmap.gov/arcgis/rest/services/USGSImageryOnly/MapServer/tile/{z}/{y}/{x}',
    {
      attribution: 'USDA, <a href="https://www.usgs.gov/the-national-map-data-delivery">USGS The National Map</a>',
      referrerPolicy: 'no-referrer', maxNativeZoom: 16, maxZoom: 19, noWrap: true,
    }
  );
  // Keep working tiles in place even if only part of the viewport has coverage.
  imagery.on('tileerror', ({tile}) => {
    tile.style.visibility = 'hidden';
    tile.classList.add('imagery-unavailable');
  });
  imagery.on('load', () => {
    status.hidden = !canvas.querySelector('.imagery-unavailable');
    status.textContent = 'Some imagery is unavailable. You can still open locations from their pins.';
  });
  imagery.once('tileerror', async () => {
    try {
      const response = await fetch(canvas.dataset.basemap);
      if (!response.ok) throw new Error('Basemap unavailable');
      const data = await response.json();
      map.createPane('outline').style.zIndex = 150;
      L.geoJSON(data, {pane: 'outline', interactive: false, style: {
        color: '#738c83', weight: 1, fillColor: '#c0d2b4', fillOpacity: 1,
      }}).addTo(map);
      map.attributionControl.addAttribution('Made with Natural Earth');
    } catch {
      // The pins and directory still work if the local outline also fails.
    }
  });
  imagery.addTo(map);

  const legend = new Map(Array.from(document.querySelectorAll('.booking-map-legend li'),
    item => [item.dataset.mapType, item]));
  const bounds = [];
  for (const point of points) {
    const position = [point.lat, point.lng];
    bounds.push(position);
    const link = document.createElement('a');
    link.href = point.url;
    link.className = 'booking-map-pin';
    const type = legend.get(point.type) || legend.get('other');
    link.dataset.mapType = type.dataset.mapType;
    link.append(type.querySelector('svg').cloneNode(true));
    const label = point.name + ' · ' + type.textContent.trim();
    link.setAttribute('aria-label', label);
    const tip = document.createElement('span');
    tip.textContent = label;
    const marker = L.marker(position, {
      keyboard: false, riseOnHover: true,
      icon: L.divIcon({className: 'booking-map-marker', html: link, iconSize: [26, 26], iconAnchor: [13, 31]}),
    }).addTo(map);
    marker.bindTooltip(tip, {direction: 'top', offset: [0, -31]});
    link.addEventListener('focus', () => marker.openTooltip());
    link.addEventListener('blur', () => marker.closeTooltip());
  }
  map.fitBounds(bounds, {padding: [42, 62], maxZoom: 14});
})();
