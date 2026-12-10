#
# This is a Shiny web application. You can run the application by clicking
# the 'Run App' button above.
#
# Find out more about building applications with Shiny here:
#
#    http://shiny.rstudio.com/
#

# Packages
library(shiny)
library(readr)
library(dplyr)
library(ggplot2)
library(plotly)
library(leaflet)
library(lubridate)

# Color palette
ggl_palette <- c("#A61C00", "#6AA84F", "#3C78D8", "#E69138",
                 "#674EA7", "#F1C232", "#45818E", "#CC0000",
                 "#3D85C6", "#A64D79")

# Events that impact fuel prices
events <- tibble(
  date = as.Date(c(
    "2014-11-27",
    "2020-03-11",
    "2022-02-24",
    "2022-03-22",
    "2022-04-01",
    "2023-01-01",
    "2023-10-07",
    "2023-12-18",
    "2025-05-14",
    "2026-02-28",
    "2026-03-19"
  )),
  event = c(
    "OPEC decision not to reduce production",
    "COVID-19 pandemic",
    "Russian invasion of Ukraine",
    "Italian excise reduction",
    "FVG increased fuel subsidies",
    "Restoration of Italian fuel excise duties",
    "Israel–Hamas war",
    "Red Sea shipping disruption",
    "Italian petrol/diesel excise reform",
    "Iran conflict",
    "Italian emergency excise reduction"
  )
)

# Load data
data <- read_tsv("aggregated_by_station.tsv", show_col_types = FALSE)

# Aggregate data - station monthly
station_monthly <- data %>%
  group_by(station_id, month, province, fuel_class, fuel_standard_name, self_service, station_type) %>%
  summarise(mean_price = weighted.mean(mean_price, n),
            min_price = min(min_price),
            max_price = max(max_price),
            n = sum(n),
            .groups = "drop")

# Aggegate data - province monthly function
get_province_monthly <- function(fuel_level, fuel, service = "All", station = "All") {
  d <- station_monthly %>%
    filter(.data[[if (fuel_level == "class") "fuel_class" else "fuel_standard_name"]] == fuel)
  
  if (service != "All") d <- d %>% filter(self_service == ifelse(service == "Self-service", 1, 0))
  if (station != "All") d <- d %>% filter(station_type == station)
  
  if (fuel_level == "class") {
    d <- d %>%
      group_by(station_id, month, province, self_service, station_type) %>%
      summarise(mean_price = weighted.mean(mean_price, n), min_price = min(min_price), max_price = max(max_price), n = sum(n), .groups = "drop")
  }
  
  d %>%
    group_by(station_id, month, province) %>%
    summarise(station_price = weighted.mean(mean_price, n), min_price = min(min_price), max_price = max(max_price), .groups = "drop") %>%
    group_by(month, province) %>%
    summarise(mean_price = mean(station_price), min_price = min(min_price), max_price = max(max_price), q25 = quantile(station_price, 0.25), median_price = median(station_price), q75 = quantile(station_price, 0.75), n_stations = n(), .groups = "drop") %>%
    mutate(month = as.Date(paste0(month, "-01")))
}

# Define UI for application that draws a histogram
ui <- fluidPage(
  titlePanel("Fuel Prices in Friuli Venezia Giulia"),
  fluidRow(
    column(3, selectInput("fuel_level", "Fuel selection", choices = c("Fuel class" = "class", "Specific fuel" = "standard"))),
    column(3, selectInput("fuel", "Fuel", choices = c("Diesel" = "diesel", "Petrol" = "petrol", "LPG" = "lpg", "Natural gas" = "natural_gas"))),
    column(3, selectInput("service", "Service type", choices = c("All", "Self-service", "Full-service"))),
    column(3, selectInput("station", "Station type", choices = c("All", sort(unique(station_monthly$station_type)))))
  ),
  
  sliderInput(
    "date_range",
    "Date range",
    min = as.Date(paste0(min(data$month), "-01")),
    max = as.Date(paste0(max(data$month), "-01")),
    value = c(
      as.Date(paste0(min(data$month), "-01")),
      as.Date(paste0(max(data$month), "-01"))
    ),
    timeFormat = "%b %Y",
    step = 30,
    width = "100%"
  ),
  
  plotlyOutput("price_trend", height = "500px")
)

# Define server logic required to draw a histogram
server <- function(input, output, session) {
  
  observeEvent(input$fuel_level, {
    choices <- if (input$fuel_level == "class") {
      c("Diesel" = "diesel", "Petrol" = "petrol", "LPG" = "lpg", "Natural gas" = "natural_gas")
    } else {
      c("B7", "E5", "LPG", "CNG", "LNG", "XTL")
    }
    updateSelectInput(session, "fuel", choices = choices)
  })
  
  output$distPlot <- renderPlot({
    # generate bins based on input$bins from ui.R
    x    <- faithful[, 2]
    bins <- seq(min(x), max(x), length.out = input$bins + 1)
    
    # draw the histogram with the specified number of bins
    hist(x, breaks = bins, col = 'darkgray', border = 'white',
         xlab = 'Waiting time to next eruption (in mins)',
         main = 'Histogram of waiting times')
  })
  
  output$price_trend <- renderPlotly({
    
    chart_data <- get_province_monthly(input$fuel_level, input$fuel, input$service, input$station)
    
    chart_data <- chart_data %>%
      filter(month >= input$date_range[1],
             month <= input$date_range[2])
    
    visible_events <- events %>%
      filter(date >= input$date_range[1],
             date <= input$date_range[2])
    
    p <- ggplot(chart_data,
                aes(x = month, y = mean_price, colour = province, fill = province, group = province)) +
      geom_ribbon(aes(ymin = q25, ymax = q75), alpha = 0.15, colour = NA, show.legend = FALSE) +
      geom_segment(data = visible_events,
                   aes(x = date, xend = date,
                       y = min(chart_data$q25), yend = max(chart_data$q75),
                       text = paste0(format(date, "%d %B %Y"), "<br>", event)),
                   inherit.aes = FALSE, colour = "grey40",
                   linetype = "dashed", linewidth = 0.5
      ) +
      geom_line(aes(text = paste0("Province: ", province,
                                  "<br>Month: ", format(month, "%b %Y"),
                                  "<br>Mean price: €", round(mean_price, 3),
                                  "<br>IQR: ", round(q25, 3), "–", round(q75, 3),
                                  "<br>Stations: ", n_stations)),
                linewidth = 0.8) +
      scale_colour_manual(values = c("GO" = ggl_palette[1], "PN" = ggl_palette[2], "TS" = ggl_palette[3], "UD" = ggl_palette[4])) +
      scale_fill_manual(values = c("GO" = ggl_palette[1], "PN" = ggl_palette[2], "TS" = ggl_palette[3], "UD" = ggl_palette[4]), guide = "none") +
      labs(x = NULL, y = "Mean price (€ / litre)", colour = "Province", fill = "Province") +
      scale_x_date(date_breaks = "1 year", date_labels = "%Y") +
      theme_minimal() 
    
    ggplotly(p, tooltip = "text") 
  })
}

# Run the application 
shinyApp(ui = ui, server = server)
