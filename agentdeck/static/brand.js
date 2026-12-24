// Dhruvanta Systems branding. The ONLY file that names an external address, and every address is shown
// as a plain link the user clicks: nothing here opens a tab, fetches anything or loads an image from outside.
(function () {
  "use strict";
  var UTM = "?utm_source=agentdeck&utm_medium=app&utm_campaign=";
  var SITES = {
    company: "https://www.dhruvantasystems.com/",
    parcho: "https://parcho.dhruvantasystems.com/",
    retail: "https://retail.dhruvantasystems.com/"
  };
  function extLink(site, campaign, text, cls) {
    var a = document.createElement("a");
    a.href = SITES[site] + UTM + campaign;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    a.textContent = text;
    if (cls) a.className = cls;
    return a;
  }
  function fill(id, build) { var n = document.getElementById(id); if (n) build(n); }
  fill("brandlink", function (a) {
    a.href = SITES.company + UTM + "topbar";
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    a.title = "agentdeck by Dhruvanta Systems";
  });
  fill("madeby", function (n) {
    while (n.firstChild) n.removeChild(n.firstChild);
    n.appendChild(document.createTextNode("Made by "));
    n.appendChild(extLink("company", "footer", "Dhruvanta Systems"));
    n.appendChild(document.createTextNode(" · "));
    n.appendChild(extLink("parcho", "footer", "Parcho"));
    n.appendChild(document.createTextNode(" · "));
    n.appendChild(extLink("retail", "footer", "Dhruvanta Retail"));
  });
  window.ADBrand = {
    extLink: extLink,
    // Product cards for the About panel. Copy comes from the approved Dhruvanta Systems draft.
    cards: [
      { site: "parcho", name: "Parcho", text: "Print from your phone. Collect at the counter. Send a PDF or a phone photo, see the price before you pay, and collect at a nearby print shop with a pickup code." },
      { site: "retail", name: "Dhruvanta Retail", text: "Our shop platform, from Dhruvanta Systems. Open your Retail shop in one click from your Parcho login, add products with pictures, count stock even offline." },
      { site: "company", name: "Dhruvanta Systems", text: "Software for sensitive data where predictability and clear boundaries matter more than feature count. Built in India." }
    ],
    trademark: "The Dhruvanta Systems name and logos are trademarks of Dhruvanta Systems and are not licensed under the Apache License."
  };
})();
