/*
 * KasGate Pay checkout badge: detects whether the checkout background behind the badge is light or dark
 * and sets data-kasgate-theme on each [data-kasgate-pay-badge] element. No dependencies.
 */
(function () {
	'use strict';

	var SELECTOR = '[data-kasgate-pay-badge]';
	var DARK_BELOW = 0.4;
	var scheduled = false;

	function parseColor(value) {
		if (!value) {
			return null;
		}
		var v = String(value).trim().toLowerCase();
		if (v === 'transparent') {
			return { r: 0, g: 0, b: 0, a: 0 };
		}
		var m = v.match(/^rgba?\(\s*([\d.]+)[\s,]+([\d.]+)[\s,]+([\d.]+)(?:\s*[,/]\s*([\d.]+%?))?\s*\)$/);
		if (!m) {
			return null;
		}
		var a = 1;
		if (typeof m[4] !== 'undefined') {
			a = m[4].indexOf('%') !== -1 ? parseFloat(m[4]) / 100 : parseFloat(m[4]);
		}
		return { r: parseFloat(m[1]), g: parseFloat(m[2]), b: parseFloat(m[3]), a: isNaN(a) ? 1 : a };
	}

	function channel(c) {
		var s = c / 255;
		return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
	}

	function luminance(color) {
		return 0.2126 * channel(color.r) + 0.7152 * channel(color.g) + 0.0722 * channel(color.b);
	}

	// Walk up from the badge through transparent ancestors to body / html, falling back to white.
	function backgroundBehind(badge) {
		var node = badge.parentElement || badge;
		var layers = [];
		while (node) {
			var c = parseColor(window.getComputedStyle(node).backgroundColor);
			if (c && c.a > 0) {
				layers.push(c);
				if (c.a >= 1) {
					break;
				}
			}
			if (node === document.documentElement) {
				break;
			}
			node = node.parentElement;
		}
		var result = { r: 255, g: 255, b: 255 };
		for (var i = layers.length - 1; i >= 0; i--) {
			var layer = layers[i];
			result = {
				r: layer.r * layer.a + result.r * (1 - layer.a),
				g: layer.g * layer.a + result.g * (1 - layer.a),
				b: layer.b * layer.a + result.b * (1 - layer.a)
			};
		}
		return result;
	}

	function updateBadge(badge) {
		var theme = luminance(backgroundBehind(badge)) < DARK_BELOW ? 'dark' : 'light';
		if (badge.getAttribute('data-kasgate-theme') !== theme) {
			badge.setAttribute('data-kasgate-theme', theme);
		}
	}

	function updateAll() {
		scheduled = false;
		var badges = document.querySelectorAll(SELECTOR);
		for (var i = 0; i < badges.length; i++) {
			updateBadge(badges[i]);
		}
	}

	function schedule() {
		if (scheduled) {
			return;
		}
		scheduled = true;
		(window.requestAnimationFrame || window.setTimeout)(updateAll, 16);
	}

	function start() {
		updateAll();

		if (window.jQuery) {
			window.jQuery(document.body).on('updated_checkout', schedule);
		}

		if (window.MutationObserver && document.body) {
			var observer = new MutationObserver(function (mutations) {
				for (var i = 0; i < mutations.length; i++) {
					var m = mutations[i];
					if (m.type === 'attributes') {
						if (!(m.target.getAttribute && m.target.getAttribute('data-kasgate-pay-badge'))) {
							schedule();
							return;
						}
						continue;
					}
					if (m.addedNodes.length || m.removedNodes.length) {
						schedule();
						return;
					}
				}
			});
			observer.observe(document.body, {
				childList: true,
				subtree: true,
				attributes: true,
				attributeFilter: ['class', 'style', 'data-theme']
			});
		}
	}

	if (document.readyState === 'loading') {
		document.addEventListener('DOMContentLoaded', start);
	} else {
		start();
	}
})();
